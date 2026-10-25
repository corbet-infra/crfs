#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-3.0-or-later
"""Render roles/rustfs/templates/rustfs.env.j2 with plain jinja2 (no Ansible needed) and check the tolerance variables:
the bundle is absent by default, present when switched on, per-key overridable, and the durability mode is a separate switch.
Also checks that every key of the bundle is a RUSTFS_ name and that no value is empty."""
import os
import re
import sys

import jinja2
import yaml

here = os.path.dirname(os.path.abspath(__file__))
root = os.path.normpath(os.path.join(here, "..", ".."))
defaults = yaml.safe_load(open(os.path.join(root, "roles/rustfs/defaults/main.yml")))
src = open(os.path.join(root, "roles/rustfs/templates/rustfs.env.j2")).read()


def combine(a, b):
    r = dict(a)
    r.update(b)
    return r


env = jinja2.Environment(undefined=jinja2.StrictUndefined)
env.filters["comment"] = lambda s: "# " + str(s)
env.filters["combine"] = combine
tpl = env.from_string(src)

base = {k: v for k, v in defaults.items() if not isinstance(v, str) or "{{" not in v}
base.update({
    "ansible_managed": "managed", "rustfs_server_cluster_nodes": ["https://203.0.113.1:9000/d"], "rustfs_root_user": "ak", "rustfs_root_password": "sk",
    "rustfs_erasure_set_drive_count": 1, "rustfs_cluster_scheme": "https", "rustfs_enable_tls": True, "rustfs_tls_path": "/t",
})
base["lookup"] = lambda *a: "x"
base["ansible_facts"] = {"user_dir": "/home/u", "user_uid": 1000}


def render(**over):
    ctx = dict(base)
    ctx.update(over)
    out = tpl.render(**ctx)
    return dict(l.split("=", 1) for l in out.splitlines() if "=" in l and not l.startswith("#")), out


def check(cond, msg):
    if not cond:
        print("FAIL", msg)
        sys.exit(1)


d, _ = render()
check("RUSTFS_DRIVE_SUSPECT_FAILURE_THRESHOLD" not in d, "bundle must be off by default")
check("RUSTFS_DURABILITY_MODE" not in d, "durability mode must be unset by default")
d, _ = render(rustfs_tolerance_tolerant=True)
bundle = defaults["rustfs_tolerance_env"]
for k, v in bundle.items():
    check(re.fullmatch(r"RUSTFS_[A-Z0-9_]+", k) is not None, f"bad key {k}")
    check(str(v) != "", f"empty value for {k}")
    check(d.get(k) == str(v), f"{k} not rendered with the bundle value")
check("RUSTFS_DURABILITY_MODE" not in d, "the bundle must not set the durability mode")
d, _ = render(rustfs_tolerance_tolerant=True, rustfs_tolerance_env_override={"RUSTFS_OBJECT_LOCK_ACQUIRE_TIMEOUT": "40", "RUSTFS_EXTRA": "1"})
check(d["RUSTFS_OBJECT_LOCK_ACQUIRE_TIMEOUT"] == "40" and d["RUSTFS_EXTRA"] == "1", "override must win and may add keys")
d, _ = render(rustfs_durability_mode="relaxed")
check(d["RUSTFS_DURABILITY_MODE"] == "relaxed", "durability mode must render")
d, _ = render(rustfs_tolerance_tolerant=True, rustfs_drive_active_check_timeout_secs=30)
check(d["RUSTFS_DRIVE_ACTIVE_CHECK_TIMEOUT_SECS"] == "30", "the explicit variable must come after (and beat) the bundle")
# units: the start gate and the hostwatch unit
svc = env.from_string(open(os.path.join(root, "roles/rustfs/templates/rustfs.service.j2")).read())
hwu = env.from_string(open(os.path.join(root, "roles/rustfs/templates/crfs-hostwatch.service.j2")).read())
uctx = dict(base)
uctx.update({"inventory_hostname": "t", "rustfs_bin_dir": "/b", "rustfs_etc_dir": "/e", "rustfs_member": "rustfs", "rustfs_base_dir": "/base",
             "rustfs_ram_dir": "/r", "rustfs_server_envfile": "/e/rustfs.env", "rustfs_start_timeout": 600, "rustfs_log_file": "/l/rustfs.log", "rustfs_binary_in_ram": False, "rustfs_server_datadirs": ["/d"], "rustfs_hostwatch_script": "/b/crfs-hostwatch.py", "rustfs_hostwatch_fence_file": "/base/status/fenced"})
check("--gate" not in svc.render(**{**uctx, "rustfs_hostwatch": False}), "no start gate unless hostwatch is on")
check("--gate --fence-file /base/status/fenced" in svc.render(**{**uctx, "rustfs_hostwatch": True}), "start gate expected with hostwatch")
u = hwu.render(**{**uctx, "rustfs_hostwatch_agent_port": 9100, "rustfs_hostwatch_options": {"wedge_seconds": 7, "min_fence": 45}})
check("--agent-port 9100" in u and "--wedge-seconds 7" in u and "--min-fence 45" in u and "--fence-file /base/status/fenced" in u, "hostwatch unit options")
check("--agent-port" not in hwu.render(**{**uctx, "rustfs_hostwatch_agent_port": 0, "rustfs_hostwatch_options": {}}), "no agent port when 0")
print("env file rendering OK")
