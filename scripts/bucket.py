#!/usr/bin/python3
# SPDX-License-Identifier: LGPL-3.0-or-later
"""bucket: create a bucket and give it a HARD byte quota through the RustFS admin API (stdlib only).

  bucket.py --ca CA.pem --env-file FILE --endpoint https://host:port --bucket NAME [--quota-bytes N] [--show]

RustFS cannot see a provider-side disk quota, and a provider quota error (EDQUOT) is not mapped to "disk full", so
the bucket quota is the guard: set it to about 80 percent of the cluster's data capacity (EC 8+2 of ten 910 GiB
accounts = 7280 GiB of data capacity -> about 5.8 TiB). FILE holds S3_ACCESS_KEY= and S3_SECRET_KEY= lines.
"""
import argparse
import importlib.util
import json
import os
import sys

AGENT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cpmd", "roles", "agent", "files", "crfs-agent.py")
spec = importlib.util.spec_from_file_location("crfs_agent", AGENT)
ba = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ba)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ca", required=True)
    ap.add_argument("--env-file", required=True)
    ap.add_argument("--endpoint", required=True)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--quota-bytes", type=int)
    ap.add_argument("--show", action="store_true")
    a = ap.parse_args()
    env = ba.load_env(a.env_file)

    def req(method, path, body=b"", query=""):
        return ba.s3_request(a.endpoint, a.ca, env["S3_ACCESS_KEY"], env["S3_SECRET_KEY"], method, path, body=body, query=query)

    st, _, _ = req("PUT", "/" + a.bucket)
    print(f"bucket {a.bucket}: {st} (200 created, 409 already ours)")
    if a.quota_bytes is not None:
        body = json.dumps({"quota": a.quota_bytes, "quota_type": "HARD"}).encode()
        st, _, data = req("PUT", "/rustfs/admin/v3/set-bucket-quota", body=body, query="bucket=" + a.bucket)
        print(f"set quota {a.quota_bytes}: HTTP {st} {data[:200].decode(errors='replace')}")
        if st not in (200, 204):
            return 1
    if a.show or a.quota_bytes is not None:
        st, _, data = req("GET", "/rustfs/admin/v3/get-bucket-quota", query="bucket=" + a.bucket)
        print(f"get quota: HTTP {st} {data[:300].decode(errors='replace')}")
        st, _, data = req("GET", "/rustfs/admin/v3/quota-stats/" + a.bucket)
        print(f"stats: HTTP {st} {data[:300].decode(errors='replace')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
