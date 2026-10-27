#!/usr/bin/python3
# SPDX-License-Identifier: LGPL-3.0-or-later
"""replace: admin API helper for replacing ONE account of a RustFS cluster (stdlib only). Used by playbooks/replace.yml.

  replace.py --ca CA.pem --env-file FILE preflight --endpoint URL [--endpoint URL ...] --target URL
  replace.py ... status   --endpoint URL [--endpoint URL ...]
  replace.py ... heal     --endpoint URL [--pool 0] [--set 0]
  replace.py ... wait     --endpoint URL [--endpoint URL ...] --timeout SECONDS

FILE holds S3_ACCESS_KEY= and S3_SECRET_KEY= lines of the cluster admin. Endpoints are the SURVIVING nodes (never the
node being replaced, except as --target for the preflight). Exit 0 = condition met, 1 = not met, 2 = usage.
"""
import argparse
import http.client
import importlib.util
import json
import os
import ssl
import sys
import time
import urllib.parse

AGENT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cpmd", "roles", "agent", "files", "crfs-agent.py")
spec = importlib.util.spec_from_file_location("crfs_agent", AGENT)
ba = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ba)


def ready(ep, ca):
    """(http status, parsed ready JSON or {}) of /minio/health/ready; (0, {}) when the node does not answer."""
    u = urllib.parse.urlparse(ep)
    try:
        c = http.client.HTTPSConnection(u.hostname, u.port, context=ssl.create_default_context(cafile=ca), timeout=30)
        c.request("GET", "/minio/health/ready")
        r = c.getresponse()
        body = r.read()
        c.close()
        try:
            return r.status, json.loads(body)
        except ValueError:
            return r.status, {}
    except (OSError, ssl.SSLError):
        return 0, {}


def unavailable(doc):
    return sorted(d.get("diskIndex") for d in (doc.get("details", {}).get("storage", {}).get("unavailableDrives") or []))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ca", required=True)
    ap.add_argument("--env-file", required=True)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("preflight", "status", "heal", "wait"):
        p = sub.add_parser(name)
        p.add_argument("--endpoint", action="append", required=True)
        if name == "preflight":
            p.add_argument("--target", required=True)
            p.add_argument("--max-unavailable", type=int, default=1, help="drives that may already be out (the target's own)")
        if name == "heal":
            p.add_argument("--pool", type=int, default=0)
            p.add_argument("--set", type=int, default=0)
        if name == "wait":
            p.add_argument("--timeout", type=int, default=600)
            p.add_argument("--interval", type=int, default=30)
    a = ap.parse_args()
    env = ba.load_env(a.env_file)

    def adm(ep, method, path, body=None, query=""):
        payload = json.dumps(body).encode() if body is not None else b""
        return ba.s3_request(ep, a.ca, env["S3_ACCESS_KEY"], env["S3_SECRET_KEY"], method, path, body=payload, query=query)

    if a.cmd == "preflight":
        ok = True
        seen = set()
        for ep in a.endpoint:
            st, doc = ready(ep, a.ca)
            out = unavailable(doc)
            seen.update(out)
            print(f"survivor {ep}: ready={st} unavailable={out}")
            ok &= st == 200
        print(f"drives out in the survivors' view: {sorted(seen)} (allowed: {a.max_unavailable})")
        ok &= len(seen) <= a.max_unavailable
        print("PREFLIGHT-OK" if ok else "PREFLIGHT-FAIL (EC:2 survives two lost drives, not three; fix the others first)")
        return 0 if ok else 1

    if a.cmd == "status":
        for ep in a.endpoint:
            st, doc = ready(ep, a.ca)
            print(f"{ep}: ready={st} unavailable={unavailable(doc)}")
        st, _, data = adm(a.endpoint[0], "GET", "/rustfs/admin/v4/heal/replacement-recovery")
        print(f"replacement-recovery: HTTP {st} {data[:1500].decode(errors='replace')}")
        return 0

    if a.cmd == "heal":
        body = {"recursive": True, "pool": a.pool, "set": a.set}
        st, _, data = adm(a.endpoint[0], "POST", "/rustfs/admin/v3/heal/", body)
        print(f"heal pool={a.pool} set={a.set}: HTTP {st} {data[:500].decode(errors='replace')}")
        return 0 if st in (200, 202) else 1

    if a.cmd == "wait":
        end = time.time() + a.timeout
        while True:
            outs = [unavailable(ready(ep, a.ca)[1]) for ep in a.endpoint]
            st, _, data = adm(a.endpoint[0], "GET", "/rustfs/admin/v4/heal/replacement-recovery")
            text = data.decode(errors="replace")
            pending = any(k in text.lower() for k in ('"running"', '"pending"', '"in_progress"', '"queued"'))
            print(f"{time.strftime('%H:%M:%S')} unavailable={outs} recovery_http={st} pending={pending}", flush=True)
            if all(not o for o in outs) and st == 200 and not pending:
                print("RECOVERED")
                return 0
            if time.time() >= end:
                print("NOT-RECOVERED-YET")
                return 1
            time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
