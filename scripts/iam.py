#!/usr/bin/python3
# SPDX-License-Identifier: LGPL-3.0-or-later
"""iam: one application user per bucket on a RustFS cluster (stdlib only, idempotent).

  iam.py --ca CA.pem --env-file ROOT.env --user-env-file APP.env --endpoint https://host:port --bucket NAME
         [--quota-bytes N (0 = no quota)] [--policy NAME] [--no-verify]

ROOT.env holds S3_ACCESS_KEY= / S3_SECRET_KEY= of the cluster admin, APP.env the same two lines for the application
user (access key = user name). Steps (every one may be repeated safely):
  1. create the bucket (409 = already ours), optional hard byte quota
  2. add-user (creates it, or sets the secret again)
  3. add-canned-policy `bucket-<NAME>`: s3:* on arn:aws:s3:::NAME and NAME/* and nothing else
  4. attach the policy to the user
  5. verify as the user: PUT/GET/DELETE in its own bucket works, a PUT into a second bucket is refused (403),
     listing all buckets shows only its own one
The admin API takes plain JSON; the secrets travel in the request body over TLS and are never printed.
"""
import argparse
import importlib.util
import json
import os
import sys
import time

AGENT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cpmd", "roles", "agent", "files", "crfs-agent.py")
spec = importlib.util.spec_from_file_location("crfs_agent", AGENT)
ba = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ba)


def policy_document(bucket):
    return {
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Action": ["s3:*"],
            "Resource": ["arn:aws:s3:::" + bucket, "arn:aws:s3:::" + bucket + "/*"],
        }],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ca", required=True)
    ap.add_argument("--env-file", required=True, help="cluster admin credentials")
    ap.add_argument("--user-env-file", required=True, help="application user credentials (S3_ACCESS_KEY = user name)")
    ap.add_argument("--endpoint", required=True)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--quota-bytes", type=int)
    ap.add_argument("--policy", help="policy name, default bucket-<bucket>")
    ap.add_argument("--no-verify", action="store_true")
    a = ap.parse_args()
    root = ba.load_env(a.env_file)
    app = ba.load_env(a.user_env_file)
    user, secret = app["S3_ACCESS_KEY"], app["S3_SECRET_KEY"]
    policy = a.policy or "bucket-" + a.bucket
    if len(user) < 3 or len(secret) < 8:
        sys.exit("refusing: user name needs >= 3 and secret >= 8 characters")

    def adm(method, path, body=None, query=""):
        payload = json.dumps(body).encode() if body is not None else b""
        return ba.s3_request(a.endpoint, a.ca, root["S3_ACCESS_KEY"], root["S3_SECRET_KEY"], method, path, body=payload, query=query)

    def as_user(method, path, body=b"", query=""):
        return ba.s3_request(a.endpoint, a.ca, user, secret, method, path, body=body, query=query)

    ok = True
    st, _, _ = adm("PUT", "/" + a.bucket)
    print(f"bucket {a.bucket}: {st} (200 created, 409 already ours)")
    ok &= st in (200, 409)
    if a.quota_bytes == 0:
        # 0 = no quota: a quota'd bucket answers 503 "authoritative bucket usage is not available yet" until the scanner has
        # published its usage, which never happened on a cluster that runs with a drive out (see the README)
        st, _, data = adm("DELETE", "/rustfs/admin/v3/quota/" + a.bucket)
        print(f"quota cleared: HTTP {st}")
        ok &= st in (200, 204)
    elif a.quota_bytes is not None:
        st, _, data = adm("PUT", "/rustfs/admin/v3/set-bucket-quota", {"quota": a.quota_bytes, "quota_type": "HARD"}, "bucket=" + a.bucket)
        print(f"quota {a.quota_bytes}: HTTP {st}")
        ok &= st in (200, 204)

    st, _, data = adm("PUT", "/rustfs/admin/v3/add-user", {"secretKey": secret, "status": "enabled"}, "accessKey=" + user)
    print(f"user {user}: HTTP {st} {'' if st in (200, 204) else data[:200].decode(errors='replace')}")
    ok &= st in (200, 204)
    st, _, data = adm("PUT", "/rustfs/admin/v3/add-canned-policy", policy_document(a.bucket), "name=" + policy)
    print(f"policy {policy}: HTTP {st} {'' if st in (200, 204) else data[:200].decode(errors='replace')}")
    ok &= st in (200, 204)
    st, _, data = adm("POST", "/rustfs/admin/v3/idp/builtin/policy/attach", {"policies": [policy], "user": user})
    print(f"attach {policy} -> {user}: HTTP {st} {'' if st in (200, 204) else data[:200].decode(errors='replace')}")
    ok &= st in (200, 204)

    if not a.no_verify and ok:
        # a fresh user and policy may need a moment to reach every node, and a fresh quota'd bucket answers 503
        # ("authoritative bucket usage is not available yet") for about a minute
        probe = "iamprobe-" + time.strftime("%Y%m%d%H%M%S")
        key = "probe-object"
        for attempt in range(1, 25):
            st, _, _ = as_user("PUT", f"/{a.bucket}/{key}", body=b"iam probe")
            if st not in (503, 403):
                break
            time.sleep(5)
        print(f"verify own bucket PUT: {st}")
        ok &= st == 200
        st, _, data = as_user("GET", f"/{a.bucket}/{key}")
        print(f"verify own bucket GET: {st} {'match' if data == b'iam probe' else 'MISMATCH'}")
        ok &= st == 200 and data == b"iam probe"
        st, _, _ = as_user("DELETE", f"/{a.bucket}/{key}")
        print(f"verify own bucket DELETE: {st}")
        ok &= st in (200, 204)
        # a bucket that is not the user's: the user must be refused
        st, _, _ = adm("PUT", "/" + probe)
        st2, _, _ = as_user("PUT", f"/{probe}/x", body=b"x")
        print(f"verify other bucket PUT refused: {st2} (probe bucket create {st})")
        ok &= st2 == 403
        st3, _, data = as_user("GET", "/")
        names = [] if st3 != 200 else sorted(set(__import__("re").findall(rb"<Name>([^<]+)</Name>", data)))
        print(f"verify bucket listing as user: HTTP {st3} -> {[n.decode() for n in names]}")
        ok &= st3 == 200 and names in ([], [a.bucket.encode()])
        adm("DELETE", "/" + probe)
    print("IAM-OK" if ok else "IAM-FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
