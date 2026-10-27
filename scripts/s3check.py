#!/usr/bin/python3
# SPDX-License-Identifier: LGPL-3.0-or-later
"""s3check: light functional check of a RustFS cluster from the controller (stdlib only, no load test).

  s3check.py --ca CA.pem --env-file FILE --endpoint https://ip:port [--endpoint ...] [--objects 100] [--size 4194304]

FILE holds S3_ACCESS_KEY= and S3_SECRET_KEY= lines (0600, /dev/shm; shredded by the caller).
Steps: readiness of every endpoint, admin info (drives online, parity), then PUT of N random objects (round
robin over the endpoints), GET of each from ANOTHER endpoint with sha256 verification, delete. Traffic from this
host is about 2 x N x size (refused above --max-bytes, default 1 GB). Exit 0 only when everything verified.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "..", "..", "cpmd", "roles", "agent", "files", "crfs-agent.py")
spec = importlib.util.spec_from_file_location("box_agent", AGENT)
ba = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ba)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ca", required=True)
    ap.add_argument("--env-file", required=True)
    ap.add_argument("--endpoint", action="append", required=True)
    ap.add_argument("--objects", type=int, default=100)
    ap.add_argument("--size", type=int, default=4 * 1024 * 1024)
    ap.add_argument("--max-bytes", type=int, default=1_000_000_000)
    ap.add_argument("--workers", type=int, default=4, help="parallel requests (a saturated shared disk needs seconds per object)")
    ap.add_argument("--expect-drives", type=int, default=0)
    ap.add_argument("--expect-parity", type=int, default=0)
    ap.add_argument("--health-path", default="/minio/health/ready")
    a = ap.parse_args()
    env = ba.load_env(a.env_file)
    ak, sk = env["S3_ACCESS_KEY"], env["S3_SECRET_KEY"]
    eps = a.endpoint
    if 2 * a.objects * a.size > a.max_bytes:
        sys.exit(f"refusing: {2 * a.objects * a.size} bytes of traffic exceeds --max-bytes")
    ok = True

    def req(ep, *args, **kw):
        return ba.s3_request(ep, a.ca, ak, sk, *args, **kw)

    # 1. readiness (no credentials needed, but the same TLS client)
    import http.client
    import ssl
    import urllib.parse
    ctx = ssl.create_default_context(cafile=a.ca)
    for ep in eps:
        u = urllib.parse.urlparse(ep)
        c = http.client.HTTPSConnection(u.hostname, u.port, context=ctx, timeout=20)
        c.request("GET", a.health_path)
        st = c.getresponse().status
        c.close()
        print(f"ready {ep}: {st}")
        ok &= st == 200

    # 2. admin info
    st, _, data = req(eps[0], "GET", "/rustfs/admin/v3/info")
    print(f"admin info: HTTP {st}")
    drives = None
    if st == 200:
        info = json.loads(data).get("info") or {}
        backend = info.get("backend") or {}
        servers = info.get("servers") or []
        total = sum(len(s.get("drives") or []) for s in servers)
        online = backend.get("onlineDisks", 0)
        offline = backend.get("offlineDisks", 0)
        par = backend.get("standardSCParity")
        per_set = backend.get("totalDrivesPerSet") or []
        sets = backend.get("totalSets") or []
        print(f"  mode={info.get('mode')} servers={len(servers)} drives_listed={total} online={online} offline={offline}")
        print(f"  sets={sets} drives_per_set={per_set} standard_parity={par} "
              f"=> data+parity = {(per_set[0] - par) if per_set else '?'}+{par}")
        if a.expect_drives:
            ok &= online == a.expect_drives and offline == 0
        if a.expect_parity:
            ok &= par == a.expect_parity
    elif a.expect_drives or a.expect_parity:
        ok = False

    # 3. objects
    bucket = "fcheck-" + time.strftime("%Y%m%d-%H%M%S")
    st, _, _ = req(eps[0], "PUT", "/" + bucket)
    for attempt in range(5):          # a node that has just restarted may answer 503 for a few seconds
        if st == 200:
            break
        time.sleep(10)
        st, _, _ = req(eps[(attempt + 1) % len(eps)], "PUT", "/" + bucket)
    print(f"mb {bucket}: {st}")
    ok &= st == 200
    if st != 200:
        print("S3CHECK-FAIL (no bucket, objects skipped)")
        return 1
    shas, t0 = {}, time.time()
    bodies = {}
    for i in range(a.objects):
        key = f"o{i:04d}"
        bodies[key] = os.urandom(a.size)
        shas[key] = hashlib.sha256(bodies[key]).hexdigest()

    def put(item):
        i, key = item
        st = 0
        for attempt in range(3):          # a request may hit a node that is in the middle of a re-admission
            st, _, _ = req(eps[(i + attempt) % len(eps)], "PUT", f"/{bucket}/{key}", body=bodies[key])
            if st == 200:
                break
        return key, st

    with ThreadPoolExecutor(a.workers) as ex:
        put_bad = [(k, st) for k, st in ex.map(put, enumerate(shas)) if st != 200]
    for k, st in put_bad:
        print(f"PUT {k}: {st}")
    ok &= not put_bad
    up = a.objects * a.size
    bodies.clear()
    t1 = time.time()

    def get(item):
        i, (key, sha) = item
        st, _, data = req(eps[(i + 1) % len(eps)], "GET", f"/{bucket}/{key}")
        return key, st, len(data), st == 200 and hashlib.sha256(data).hexdigest() == sha

    good = bad = down = 0
    with ThreadPoolExecutor(a.workers) as ex:
        for key, st, n, match in ex.map(get, enumerate(shas.items())):
            down += n
            if match:
                good += 1
            else:
                bad += 1
                print(f"GET {key}: {st} mismatch")
    t2 = time.time()
    with ThreadPoolExecutor(a.workers) as ex:
        list(ex.map(lambda ik: req(eps[ik[0] % len(eps)], "DELETE", f"/{bucket}/{ik[1]}"), enumerate(shas)))
    st, _, _ = req(eps[0], "DELETE", "/" + bucket)
    print(f"objects={a.objects} size={a.size} put_ok={a.objects - len(put_bad)} verified={good} bad={bad} "
          f"up={up / 1e6:.0f}MB in {t1 - t0:.1f}s down={down / 1e6:.0f}MB in {t2 - t1:.1f}s bucket_delete={st}")
    ok &= good == a.objects and bad == 0
    print("S3CHECK-OK" if ok else "S3CHECK-FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
