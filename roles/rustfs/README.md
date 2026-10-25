<!-- SPDX-License-Identifier: LGPL-3.0-or-later -->
# Role `rustfs`

Installs and configures one RustFS node as a rootless `systemd --user` service. It does not start or restart the
service itself; `playbooks/cluster.yml` orders that (start every stopped node together, restart changed nodes one
at a time and wait for `/minio/health/ready`). Tasks you can include on their own: `start.yml`, `restart.yml`, `ready.yml`.

## Credit

The interface of this role (`*_server_port`, `*_server_datadirs`, `*_server_cluster_nodes`, `*_enable_tls`,
`*_root_user`, `*_root_password`, `*_server_env_extra`, the split into install / config / handlers) follows
**[ricsanfre/ansible-role-minio](https://github.com/ricsanfre/ansible-role-minio)** (MIT, Copyright (c) 2021 ricsanfre),
which is the well-tested way to run distributed MinIO. RustFS takes MinIO-style environment variables, so the idea
carries over. We did not fork it: its server install is root-only (users and groups, `/etc`, `/usr/local/bin`, a
system unit, `become`, `mc` in a pip venv under `/opt`, the `dl.minio.io` URL scheme) and about three quarters of the
lines that matter (install, unit, env file, handlers, defaults) would have been rewritten, so this role is a small
clean one with the same variable names where they apply.

The MIT license of that project, as required:

```
MIT License

Copyright (c) 2021 ricsanfre

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Variables that matter

| Variable | Default | Meaning |
|---|---|---|
| `rustfs_version`, `rustfs_sha256`, `rustfs_download_url` | 1.0.3 + checksum | pinned static (musl) release |
| `rustfs_server_port` | 9000 | S3 port (use the one your account was assigned) |
| `rustfs_cluster_group` | `""` | inventory group whose members form ONE distributed set; empty = single node |
| `rustfs_storage_class_standard` | `EC:2` | parity; 10 drives -> 8+2; `""` for a single drive |
| `rustfs_creds_sops` | `""` (required) | absolute path of a sops file with `rustfs_access_key`, `rustfs_secret_key` |
| `rustfs_enable_tls` / `rustfs_ca_cert_file` | true / required | leaf per node signed by your CA (CA key from sops `ca_key`, via stdin, never on disk) |
| `rustfs_console_enable` | false | console off: no second listener |
| `rustfs_server_env_extra` | `""` | raw `KEY=VALUE` lines appended to the env file |
| `rustfs_tolerance_tolerant`, `rustfs_tolerance_env`, `rustfs_tolerance_env_override` | false, bundle, `{}` | keep slow-but-alive drives in the set and widen timeouts for shared disks and flapping nodes (README, "Running on busy shared disks") |
| `rustfs_durability_mode` | `""` (RustFS `strict`) | `relaxed` / `none`: a data-safety decision, see the comment in `defaults/main.yml` |

TLS layout used by RustFS: `RUSTFS_TLS_PATH` holds `rustfs_cert.pem`, `rustfs_key.pem` and `ca.crt` (the CA that the
nodes trust for each other). The leaf SAN lists the node's name and address plus `localhost` and `127.0.0.1`.
