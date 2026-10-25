#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-3.0-or-later
"""State machine of roles/rustfs/files/crfs-hostwatch.py against a fake node: a TCP listener that accepts and never answers a TLS
handshake (the wedge), then a healthy one. The 'systemctl' commands are replaced by files. Takes ~15 s; standard library only."""
import argparse
import importlib.util
import os
import shlex
import socket
import sys
import tempfile
import threading
import time

here = os.path.dirname(os.path.abspath(__file__))
path = os.path.normpath(os.path.join(here, "..", "..", "roles", "rustfs", "files", "crfs-hostwatch.py"))
spec = importlib.util.spec_from_file_location("hostwatch", path)
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)

tmp = tempfile.mkdtemp(prefix="hostwatch-test-")
active = os.path.join(tmp, "active")
open(active, "w").close()
srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(16)
port = srv.getsockname()[1]
held = []


def accept_forever():
    while True:
        try:
            c, _ = srv.accept()
            held.append(c)  # accepted, never answered: TCP up, TLS never completes
        except OSError:
            return


threading.Thread(target=accept_forever, daemon=True).start()
a = argparse.Namespace(
    host="127.0.0.1", port=port, data_dir=tmp, fence_file=os.path.join(tmp, "fenced"), status_file="/dev/null",
    kill_cmd=f"sh -c 'rm -f {active}; touch {tmp}/killed'", start_cmd=f"sh -c 'touch {active} {tmp}/started'", active_cmd=f"test -f {active}",
    interval=0.3, tls_timeout=0.4, disk_every=0.5, wedge_seconds=2.0, start_grace=0.0, min_fence=1.0, max_fence=8.0, flap_window=30.0,
    healthy_disk_s=2.0, healthy_probes=3, slow_disk_s=3.0, drain_disk_s=15.0, agent_port=0, agent_bind="127.0.0.1", status_every=1000,
    show_cmd=None, event_log=None, event_log_max=1000000)
w = hw.Watch(a)


def until(cond, secs, what):
    t = time.time()
    while time.time() - t < secs:
        w.step()
        if cond():
            return
        time.sleep(a.interval)
    print("FAIL:", what)
    sys.exit(1)


until(lambda: os.path.exists(f"{tmp}/killed"), 8, "a wedged node must be killed after wedge_seconds")
assert os.path.exists(a.fence_file), "the fence file must exist after the kill"
assert w.agent_text == "down", w.agent_text
# fenced: the gate refuses a start while the fence stands
import subprocess
assert subprocess.run([sys.executable, path, "--gate", "--fence-file", a.fence_file]).returncode == 1
until(lambda: os.path.exists(f"{tmp}/started"), 8, "the node must be started again after min_fence and healthy disk probes")
assert not os.path.exists(a.fence_file), "the fence must be lifted at re-admission"
assert subprocess.run([sys.executable, path, "--gate", "--fence-file", a.fence_file]).returncode == 0
# a second wedge right after the re-admission doubles the fence time (hysteresis)
os.unlink(f"{tmp}/killed")
until(lambda: os.path.exists(f"{tmp}/killed"), 8, "the re-admitted node wedges again and must be fenced again")
assert w.backoff == 2.0, "the fence time must double after a quick re-wedge, got %s" % w.backoff
print("hostwatch state machine OK")
