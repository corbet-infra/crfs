#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-3.0-or-later
"""crfs-hostwatch: a small host-aware layer for one RustFS node on a shared host (python3 standard library only).

What it does, in this order of importance:

1. Self-fencing. A node whose host disk is saturated can WEDGE: the TCP port still accepts connections, but the process
   (its threads sit in uninterruptible disk waits) never completes a TLS handshake. For its peers and for the load
   balancer that is worse than a dead node: lock RPCs, shard reads and health checks hang until their timeouts instead of
   failing at once. The watcher probes the node's own TLS endpoint; when the probe fails for `--wedge-seconds` in a row it
   kills the process and keeps it down ("fenced") while the host disk is unhealthy, so everybody sees connection refused
   (instant) instead of a hang. It lets the node start again only after `--healthy-probes` consecutive disk probes were
   fast, and it backs off exponentially if the node wedges again soon after a re-admission (hysteresis, no flapping).
2. Agent check. A tiny TCP responder for HAProxy's `agent-check` that answers `up 100%`, `up 40%`, `drain` or `down` from the
   same sensors, so a balancer can send fewer front-node requests to a busy host instead of ejecting it.
3. Start gate. `--gate` exits non-zero while the node is fenced; use it as `ExecStartPre=` of the RustFS unit so that
   `Restart=always` cannot restart the process into a saturated disk.

Sensors (cheap, no root, all optional): own TLS health probe, a disk probe that repeats the sync chain of one PUT on the data
filesystem (create, write, fsync, fsync of the directory, rename, unlink) with a hard time limit, host-wide I/O pressure from
/proc/pressure/io when it exists. State is kept in memory and in a small JSON file; the fence flag is a file.
"""
import argparse
import json
import os
import shlex
import socket
import ssl
import subprocess
import sys
import threading
import time


def now():
    return time.monotonic()


class Sensors:
    def __init__(self, a):
        self.a = a
        self.tls_ok = True
        self.tls_ms = 0
        self.tls_fail_since = None
        self.disk_ms = None  # duration of the last COMPLETED disk probe
        self.disk_running_since = None  # a probe that has not completed yet
        self.disk_hist = []
        self.disk_seq = 0
        self.disk_ok = None
        self.disk_last_start = 0.0
        self.psi_some = None
        self.psi_full = None
        self.lock = threading.Lock()
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE

    def probe_tls(self):
        """connect + TLS handshake + GET /minio/health/live, one timeout for all of it"""
        t0 = now()
        ok = False
        try:
            with socket.create_connection((self.a.host, self.a.port), timeout=self.a.tls_timeout) as s:
                s.settimeout(self.a.tls_timeout)
                with self.ctx.wrap_socket(s, server_hostname=self.a.host) as ss:
                    ss.sendall(b"GET /minio/health/live HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                    ok = ss.recv(64).startswith(b"HTTP/1.1 200")
        except Exception:
            ok = False
        with self.lock:
            self.tls_ms = round((now() - t0) * 1000)
            self.tls_ok = ok
            if ok:
                self.tls_fail_since = None
            elif self.tls_fail_since is None:
                self.tls_fail_since = now()

    def _disk_once(self):
        d = os.path.join(self.a.data_dir, ".hostwatch")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "probe.%d" % os.getpid())
        t0 = now()
        fd = os.open(p, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        os.write(fd, b"x" * 4096)
        os.fsync(fd)
        os.close(fd)
        dfd = os.open(d, os.O_RDONLY)
        os.fsync(dfd)
        os.rename(p, p + ".r")
        os.fsync(dfd)
        os.unlink(p + ".r")
        os.close(dfd)
        return now() - t0

    def probe_disk(self):
        """runs in a thread; a probe that hangs keeps disk_running_since set, which the decision logic reads as 'at least this slow'"""
        with self.lock:
            if self.disk_running_since is not None or now() - self.disk_last_start < self.a.disk_every:
                return
            self.disk_running_since = now()
            self.disk_last_start = now()

        def run():
            try:
                dur = self._disk_once()
            except Exception:
                dur = None
            with self.lock:
                self.disk_running_since = None
                self.disk_ms = None if dur is None else round(dur * 1000)
                self.disk_ok = dur is not None
                self.disk_seq += 1
                if dur is not None:
                    self.disk_hist = (self.disk_hist + [dur])[-12:]

        threading.Thread(target=run, daemon=True).start()

    def disk_seconds(self):
        """best current estimate: the longer of the last completed probe and the age of a probe still running"""
        with self.lock:
            run = (now() - self.disk_running_since) if self.disk_running_since is not None else 0.0
            last = (self.disk_ms or 0) / 1000.0
            return max(run, last)

    def probe_psi(self):
        try:
            for ln in open("/proc/pressure/io"):
                f = ln.split()
                v = float(f[1].split("=")[1])
                if f[0] == "some":
                    self.psi_some = v
                elif f[0] == "full":
                    self.psi_full = v
        except Exception:
            pass


class Watch:
    def __init__(self, a):
        self.a = a
        self.s = Sensors(a)
        self.fenced = os.path.exists(a.fence_file)
        self.fenced_at = None
        self.last_readmit = None
        self.backoff = a.min_fence
        self.healthy = 0
        self.seen_seq = 0
        self.started_at = None
        self.agent_text = "up 100%"
        self.log_lines = []
        self.unit_key = None
        self.unit_checked = 0

    def log(self, msg, persist=True):
        print("%s %s" % (time.strftime("%H:%M:%S"), msg), flush=True)
        if persist and self.a.event_log:
            self.persist("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S%z"), msg))

    def persist(self, line):
        """one line per decision in a size-capped file (rotated to .1 at --event-log-max bytes, one generation kept)"""
        try:
            path = self.a.event_log
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            if os.path.exists(path) and os.path.getsize(path) >= self.a.event_log_max:
                os.replace(path, path + ".1")
            with open(path, "a") as f:
                f.write(line)
        except Exception:
            pass

    def watch_unit(self):
        """log every change of the RustFS unit's invocation or result with systemd's own exit reason"""
        if not self.a.show_cmd or now() - self.unit_checked < 10:
            return
        self.unit_checked = now()
        r = self.run_cmd(self.a.show_cmd)
        if r is None or r.returncode != 0:
            return
        props = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
        key = (props.get("InvocationID"), props.get("ActiveState"), props.get("Result"))
        if key != self.unit_key:
            if self.unit_key is not None:
                self.log("unit: " + " ".join("%s=%s" % kv for kv in sorted(props.items())) + " | " + self.status_json())
            self.unit_key = key

    def run_cmd(self, cmd):
        try:
            return subprocess.run(shlex.split(cmd), capture_output=True, text=True, timeout=30)
        except Exception as e:
            self.log("command failed: %s (%s)" % (cmd, type(e).__name__))
            return None

    def active(self):
        r = self.run_cmd(self.a.active_cmd)
        return r is not None and r.returncode == 0

    def set_fence(self, on):
        self.fenced = on
        if on:
            open(self.a.fence_file, "w").write(str(time.time()))
            self.fenced_at = now()
        else:
            try:
                os.unlink(self.a.fence_file)
            except FileNotFoundError:
                pass

    def agent_status(self):
        if self.fenced:
            return "down"
        d = self.s.disk_seconds()
        if self.s.tls_fail_since is not None and now() - self.s.tls_fail_since > self.a.wedge_seconds / 2:
            return "drain"
        if d >= self.a.drain_disk_s:
            return "drain"
        if d >= self.a.slow_disk_s:
            pct = max(10, int(100 * self.a.slow_disk_s / d))
            return "up %d%%" % pct
        return "up 100%"

    def step(self):
        a, s = self.a, self.s
        s.probe_disk()
        s.probe_psi()
        self.watch_unit()
        running = self.active()
        if running:
            s.probe_tls()
        else:
            s.tls_fail_since = None  # a stopped node is not 'failing for N seconds'
        if self.fenced:
            # re-admit only after enough consecutive fast disk probes and the minimum fence time
            if s.disk_seq != self.seen_seq:  # a new probe completed: count it once
                self.seen_seq = s.disk_seq
                self.healthy = self.healthy + 1 if (s.disk_ok and s.disk_ms / 1000.0 < a.healthy_disk_s) else 0
            elif s.disk_seconds() >= a.healthy_disk_s:  # a probe is still running and already too slow
                self.healthy = 0
            if self.healthy >= a.healthy_probes and now() - self.fenced_at >= self.backoff:
                self.set_fence(False)
                self.last_readmit = now()
                self.started_at = now()
                self.healthy = 0
                self.log("re-admit: disk probes fast (%d ms), starting the node" % (s.disk_ms or 0))
                self.run_cmd(a.start_cmd)
        else:
            if running and self.started_at is None:
                self.started_at = now()
            in_grace = self.started_at is not None and now() - self.started_at < a.start_grace
            if running and not in_grace and s.tls_fail_since is not None and now() - s.tls_fail_since >= a.wedge_seconds:
                # fence: kill, keep down; repeated wedges soon after a re-admission lengthen the fence time
                if self.last_readmit is not None and now() - self.last_readmit < a.flap_window:
                    self.backoff = min(self.backoff * 2, a.max_fence)
                else:
                    self.backoff = a.min_fence
                self.log("WEDGE: TLS probe failing for %.0f s (disk probe %.1f s): fencing for at least %d s" % (now() - s.tls_fail_since, s.disk_seconds(), self.backoff))
                self.set_fence(True)
                self.healthy = 0
                self.started_at = None
                self.run_cmd(a.kill_cmd)
            elif not running and os.path.exists(a.fence_file):
                self.fenced = True
            elif not running:
                self.started_at = None
        self.agent_text = self.agent_status()

    def serve_agent(self):
        if not self.a.agent_port:
            return
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.a.agent_bind, self.a.agent_port))
        srv.listen(16)

        def loop():
            while True:
                try:
                    c, _ = srv.accept()
                    c.sendall((self.agent_text + "\n").encode())
                    c.close()
                except Exception:
                    time.sleep(0.2)

        threading.Thread(target=loop, daemon=True).start()

    def status_json(self):
        s = self.s
        return json.dumps({"fenced": self.fenced, "agent": self.agent_text, "tls_ok": s.tls_ok, "tls_ms": s.tls_ms, "disk_ms": s.disk_ms,
                           "disk_running_s": round(s.disk_seconds(), 1), "psi_io_some": s.psi_some, "psi_io_full": s.psi_full, "backoff_s": self.backoff})

    def run(self):
        self.serve_agent()
        last_status = 0
        while True:
            try:
                self.step()
            except Exception as e:
                self.log("step failed: %s %s" % (type(e).__name__, e))
            if now() - last_status > self.a.status_every:
                last_status = now()
                self.log(self.status_json(), persist=False)
                try:
                    open(self.a.status_file, "w").write(self.status_json())
                except Exception:
                    pass
            time.sleep(self.a.interval)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default="127.0.0.1", help="address of the node's own S3/health listener")
    p.add_argument("--port", type=int, default=9000)
    p.add_argument("--data-dir", required=False, help="directory on the data filesystem for the disk probe")
    p.add_argument("--fence-file", required=False)
    p.add_argument("--status-file", default="/dev/null")
    p.add_argument("--kill-cmd", required=False, help="e.g. 'systemctl --user kill -s KILL rustfs.service'")
    p.add_argument("--start-cmd", required=False, help="e.g. 'systemctl --user start --no-block rustfs.service'")
    p.add_argument("--active-cmd", required=False, help="exit status 0 while the node process runs, e.g. 'systemctl --user is-active --quiet rustfs.service'")
    p.add_argument("--event-log", default=None, help="append every decision and every RustFS unit change as one line to this file")
    p.add_argument("--event-log-max", type=int, default=1000000)
    p.add_argument("--show-cmd", default=None, help="e.g. 'systemctl --user show rustfs.service -p InvocationID -p ActiveState -p Result -p ExecMainStatus -p ExecMainCode -p NRestarts'")
    p.add_argument("--interval", type=float, default=2.0)
    p.add_argument("--tls-timeout", type=float, default=3.0)
    p.add_argument("--disk-every", type=float, default=5.0, help="seconds between disk probes")
    p.add_argument("--wedge-seconds", type=float, default=10.0, help="TLS probe failing this long in a row means wedged")
    p.add_argument("--start-grace", type=float, default=60.0, help="no wedge decision this long after a start")
    p.add_argument("--min-fence", type=float, default=30.0)
    p.add_argument("--max-fence", type=float, default=600.0)
    p.add_argument("--flap-window", type=float, default=300.0, help="a wedge within this time of a re-admission doubles the fence time")
    p.add_argument("--healthy-disk-s", type=float, default=2.0, help="a disk probe faster than this counts as healthy")
    p.add_argument("--healthy-probes", type=int, default=6, help="consecutive healthy disk probes before re-admission")
    p.add_argument("--slow-disk-s", type=float, default=3.0, help="agent: above this the weight drops")
    p.add_argument("--drain-disk-s", type=float, default=15.0, help="agent: above this the answer is drain")
    p.add_argument("--agent-port", type=int, default=0, help="HAProxy agent-check port (0 = off)")
    p.add_argument("--agent-bind", default="0.0.0.0")
    p.add_argument("--status-every", type=float, default=30.0)
    p.add_argument("--gate", action="store_true", help="exit 1 while fenced, 0 otherwise (ExecStartPre of the RustFS unit)")
    a = p.parse_args()
    if not a.fence_file:
        p.error("--fence-file is required")
    if a.gate:
        sys.exit(1 if os.path.exists(a.fence_file) else 0)
    for need in ("data_dir", "kill_cmd", "start_cmd", "active_cmd"):
        if not getattr(a, need):
            p.error("--%s is required" % need.replace("_", "-"))
    Watch(a).run()


if __name__ == "__main__":
    main()
