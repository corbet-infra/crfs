<!-- SPDX-License-Identifier: LGPL-3.0-or-later -->
# corbet.crfs - RustFS on rented seedbox accounts

An Ansible collection that installs and configures [RustFS](https://github.com/rustfs/rustfs) (an S3-compatible,
erasure-coded object store) as rootless `systemd --user` units on unprivileged seedbox accounts. It provides a
distributed mode in which every member of an inventory group becomes one drive of a single erasure set, issues a
TLS leaf per node from a CA held in sops, and adds a periodic account quota watch. Nothing runs as root and nothing
uses `become`.

The collection contains two roles (`rustfs`, `quotawatch`), seven playbook files, standard-library Python helper
scripts and two fixture tests. It ships no Ansible modules or plugins.

| Role | Purpose |
|---|---|
| `rustfs` | Pinned, checksummed RustFS binary; TLS leaf per node; `systemd --user` unit; distributed endpoint list over an inventory group; readiness waits; start/restart/drain tasks; optional wedge watchdog |
| `quotawatch` | Timer that records disk, file and RAM usage of the account and can push a copy into the cluster's `crfs-ops` bucket |

| Playbook file | Purpose |
|---|---|
| `cluster.yml` | Configure every node without starting, start stopped nodes together, rolling-restart changed nodes one at a time |
| `service.yml` | One-off start / stop / restart of the RustFS unit |
| `check.yml` | Functional S3 check of the whole cluster from the controller |
| `bucket.yml` | Create a bucket and set a hard byte quota |
| `iam.yml` | Create one application user per bucket and verify the access pattern |
| `iam_user.yml` | Task file included by `iam.yml` once per user (not a standalone playbook) |
| `replace.yml` | Replace one dead account by a fresh one that takes over its slot |

## Requirements

- Ansible `>= 2.16.0` (`meta/runtime.yml`).
- The sibling collection `corbet.cpmd >= 0.1.0` (`galaxy.yml`). The `rustfs` role uses its `tls` role and `sops`
  lookup; `quotawatch` includes its `agent` role; `replace.yml` imports its `bootstrap` playbook.
- Debian `bookworm` on x86_64, a rootless `systemd --user` session with lingering enabled, and a Python 3 on the
  target.
- A CA certificate readable on the controller and a sops file with the cluster credentials (see below).

## Minimal usage

Inventory (`examples/inventory/` shows the same structure). `EC:2` needs at least four drives, so the example
uses four hosts:

```yaml
all:
  vars:
    ansible_user: user
    rustfs_creds_sops: /path/to/cluster.sops.yml   # keys: rustfs_access_key, rustfs_secret_key, ca_key
    rustfs_ca_cert_file: /path/to/ca.pem
    rustfs_server_port: 9000
  children:
    cluster:
      hosts:
        host-a:
          ansible_host: 192.0.2.10
        host-b:
          ansible_host: 192.0.2.11
        host-c:
          ansible_host: 192.0.2.12
        host-d:
          ansible_host: 192.0.2.13
      vars:
        rustfs_cluster_group: cluster
        rustfs_storage_class_standard: "EC:2"
```

Install the collections and run the cluster playbook:

```sh
ansible-galaxy collection install git+https://git.corbet.ch/corbet-infra/crfs.git   # pulls corbet.cpmd
ansible-playbook corbet.crfs.cluster --check --diff    # dry run
ansible-playbook corbet.crfs.cluster                   # configure, start all, wait for ready
ansible-playbook corbet.crfs.check -e check_group=cluster \
    -e check_expect_drives=4 -e check_expect_parity=2  # EC:2 over four drives
```

The accounts must first be prepared with `corbet.cpmd`: the `rustfs` role uses its `tls` role and `sops` lookup,
`quotawatch` includes its `agent` role, and `replace.yml` imports its `bootstrap` playbook. `cluster.yml` itself
only handles RustFS and the quota watch.

## Playbook interface

All playbooks run from the controller (`hosts: localhost`) except `cluster.yml`, `service.yml` and the target
plays of `replace.yml`.

| Playbook | Variables | Notes |
|---|---|---|
| `cluster.yml` | `target` (default `cluster`) | Runs `quotawatch` and `rustfs` on every target, starts stopped nodes with `strategy: free`, then restarts changed nodes with `serial: 1` and a readiness/drain wait |
| `service.yml` | `target` (required), `action` = `start` \| `stop` \| `restart`, `service_serial` (default `1`) | `stop` never touches anything else; `start` / `restart` wait for ready |
| `check.yml` | `check_group` (default `cluster`), `check_objects` (default `100`), `check_size` (default `4194304`), `check_workers` (default `4`), `check_expect_drives` (default `0`), `check_expect_parity` (default `0`) | Writes credentials to `/dev/shm` and shreds them; fails unless `s3check.py` prints `S3CHECK-OK` |
| `bucket.yml` | `check_group` (default `cluster`), `bucket` (required), `quota_bytes` (optional) | Without `quota_bytes` it only shows the current quota |
| `iam.yml` | `check_group` (default `cluster`), `iam_users` (inventory variable), `iam_only` (optional user name), `iam_default_quota_bytes` (default `6253000000000`) | See the `iam_users` entry keys below |
| `iam_user.yml` | included with `iam_item` | One user: credentials, optional access-key check, bucket/user/policy/verification |
| `replace.yml` | `target` (required), `check_group` (default `cluster`), `replace_confirm` (must be `yes`), `replace_auto_wait` (default `600`), `replace_heal_wait` (default `21600`) | Preflight, bootstrap, install, self-heal or erasure-set heal, recovery wait, shard proof, functional check |

Each entry of `iam_users` (a group variable of the target group) has these keys:

| Key | Required | Meaning |
|---|---|---|
| `user` | yes | RustFS user name and S3 access key of the application user (at least 3 characters) |
| `bucket` | yes | Bucket the user may use; created if missing |
| `sops_file` | yes | sops file holding the secret |
| `secret_sops_key` | yes | key of the secret in that sops file (at least 8 characters) |
| `access_sops_key` | no | if set, its value must equal `user` (checked) |
| `quota_bytes` | no | hard bucket quota; defaults to `iam_default_quota_bytes` |

## Role `rustfs` variables

Defaults are from `roles/rustfs/defaults/main.yml`.

### Release and layout

| Variable | Default | Purpose |
|---|---|---|
| `rustfs_version` | `1.0.3` | Pinned release |
| `rustfs_download_url` | GitHub release URL built from `rustfs_version` | Download location (musl x86_64 zip) |
| `rustfs_sha256` | pinned hash | Checksum of the downloaded zip |
| `rustfs_member` | `rustfs` | File name inside the release archive |
| `rustfs_base_dir` | `{{ user_dir }}/cold` | Root of all account data |
| `rustfs_bin_dir` | `{{ rustfs_base_dir }}/bin` | Unpacked binary and the watchdog script |
| `rustfs_etc_dir` | `{{ rustfs_base_dir }}/etc` | Environment file and pinned checksum |
| `rustfs_tls_dir` | `{{ rustfs_base_dir }}/tls` | Leaf material shared with other services |
| `rustfs_tls_path` | `{{ rustfs_base_dir }}/tls-rustfs` | Directory `RUSTFS_TLS_PATH` points at |
| `rustfs_server_datadirs` | `[{{ rustfs_base_dir }}/data/rustfs]` | Data directory for a single node |
| `rustfs_log_dir` | `{{ rustfs_base_dir }}/log` | Log directory |
| `rustfs_log_file` | `{{ rustfs_log_dir }}/rustfs.log` | Unit stdout/stderr file (`""` disables the redirect) |
| `rustfs_start_timeout` | `600` | `TimeoutStartSec` of the unit |
| `rustfs_binary_in_ram` | `false` | Run the binary from the account's private tmpfs instead of disk |
| `rustfs_binary_sha256` | pinned hash | sha256 of the unpacked binary, verified on every tmpfs start |
| `rustfs_ram_dir` | `/run/user/{{ user_uid }}/crfs` | Private tmpfs directory |
| `rustfs_server_envfile` | `{{ rustfs_etc_dir }}/rustfs.env` | Environment file path |

### Server and cluster

| Variable | Default | Purpose |
|---|---|---|
| `rustfs_server_port` | `9000` | S3 port |
| `rustfs_server_addr` | `""` | Listen address; empty means all interfaces |
| `rustfs_site_region` | `""` | Value for `RUSTFS_REGION` when set |
| `rustfs_console_enable` | `false` | Console listener (off by default) |
| `rustfs_cluster_group` | `""` | Inventory group forming one distributed set; empty = single node |
| `rustfs_cluster_scheme` | `https` if TLS else `http` | Scheme of the endpoint URLs |
| `rustfs_cluster_domain` | `""` | If set, endpoints are `<inventory name>.<domain>` instead of addresses |
| `rustfs_cluster_data_path` | `/home/{{ ansible_user }}/cold/data/rustfs` | Data path used in the endpoint URLs |
| `rustfs_server_cluster_nodes` | computed | Endpoint URL list, or `[]` for a single node |
| `rustfs_storage_class_standard` | `EC:2` | Parity (`""` for a single drive) |
| `rustfs_server_env_extra` | `""` | Raw `KEY=VALUE` lines appended to the env file |

### Node tuning

| Variable | Default | Purpose |
|---|---|---|
| `rustfs_erasure_set_drive_count` | number of cluster nodes | Pins the erasure-set width at first start |
| `rustfs_override_cpu_cores` | `2` | Value for `RUSTFS_OVERRIDE_CPU_CORES` |
| `rustfs_override_memory_bytes` | `1310720000` | Value for `RUSTFS_OVERRIDE_MEMORY_BYTES` |
| `rustfs_tls_reload` | `true` | Pick up renewed certificates without a restart |
| `rustfs_drive_timeout_profile` | `high_latency` | RustFS drive-timeout profile |
| `rustfs_drive_active_check_timeout_secs` | `""` | Explicit health-probe timeout; empty = RustFS default |
| `rustfs_scanner_speed` | `slow` | Scanner speed |
| `rustfs_durability_mode` | `""` | `strict` (default), `relaxed` or `none` |
| `rustfs_tolerance_tolerant` | `false` | Enable the tolerance bundle (below) |
| `rustfs_tolerance_env` | bundle map | Keys and values of the tolerance bundle |
| `rustfs_tolerance_env_override` | `{}` | Per-host/group replacements or additions to the bundle |
| `rustfs_check_update` | `false` | Startup update check |
| `rustfs_log_level` | `warn` | `RUSTFS_OBS_LOGGER_LEVEL` |
| `rustfs_log_max_total_bytes` | `268435456` | Log size cap |
| `rustfs_object_data_cache` | `false` | In-memory object data cache |
| `rustfs_rpc_secret_sops_key` | `""` | sops key for `RUSTFS_RPC_SECRET`; empty = derive from root keys |

### Credentials and TLS

| Variable | Default | Purpose |
|---|---|---|
| `rustfs_creds_sops` | `""` (required) | Absolute path of a sops file with `rustfs_access_key` and `rustfs_secret_key` |
| `rustfs_root_user` | `lookup('corbet.cpmd.sops', rustfs_creds_sops, 'rustfs_access_key')` | Cluster root access key |
| `rustfs_root_password` | `lookup('corbet.cpmd.sops', rustfs_creds_sops, 'rustfs_secret_key')` | Cluster root secret |
| `rustfs_enable_tls` | `true` | Enable TLS on the S3 listener |
| `rustfs_ca_cert_file` | `""` (required with TLS) | CA certificate path on the controller |
| `rustfs_ca_key_sops_file` | `{{ rustfs_creds_sops }}` | sops file holding the CA key |
| `rustfs_ca_key_sops_key` | `ca_key` | Key of the CA key in that file |
| `rustfs_leaf_days` | `825` | Validity of the issued leaf |
| `rustfs_tls_names` | `[{{ cpmd_label | default(inventory_hostname) }}, localhost]` | SAN DNS names |
| `rustfs_tls_ips` | `[{{ ansible_host }}, 127.0.0.1]` | SAN IP addresses |

### Health and watchdog

| Variable | Default | Purpose |
|---|---|---|
| `rustfs_health_path` | `/minio/health/ready` | Readiness path used by all waits |
| `rustfs_ready_retries` | `60` | Readiness retries |
| `rustfs_ready_delay` | `5` | Seconds between readiness retries |
| `rustfs_hostwatch` | `false` | Install and enable `crfs-hostwatch` |
| `rustfs_hostwatch_script` | `{{ rustfs_bin_dir }}/crfs-hostwatch.py` | Installed script path |
| `rustfs_hostwatch_fence_file` | `{{ rustfs_base_dir }}/status/fenced` | Fence marker read by the start gate |
| `rustfs_hostwatch_agent_port` | `0` | HAProxy agent-check port; `0` disables it |
| `rustfs_hostwatch_options` | `{}` | Extra `crfs-hostwatch.py` options (names with underscores), e.g. `{wedge_seconds: 10, healthy_probes: 6}` |

### Tolerance bundle keys (`rustfs_tolerance_env`)

| Key | Value |
|---|---|
| `RUSTFS_DRIVE_SUSPECT_FAILURE_THRESHOLD` | `1000` |
| `RUSTFS_DRIVE_ACTIVE_CHECK_TIMEOUT_SECS` | `120` |
| `RUSTFS_DRIVE_TIMEOUT_HEALTH_ACTION` | `ignore_scanner` |
| `RUSTFS_HEALTH_OBJECT_PROGRESS_ENABLE` | `false` |
| `RUSTFS_DRIVE_MAX_TIMEOUT_DURATION` | `300` |
| `RUSTFS_DRIVE_METADATA_TIMEOUT_SECS` | `120` |
| `RUSTFS_DRIVE_DISK_INFO_TIMEOUT_SECS` | `120` |
| `RUSTFS_DRIVE_LIST_DIR_TIMEOUT_SECS` | `120` |
| `RUSTFS_DRIVE_WALKDIR_TIMEOUT_SECS` | `120` |
| `RUSTFS_DRIVE_WALKDIR_STALL_TIMEOUT_SECS` | `120` |
| `RUSTFS_DRIVE_WALKDIR_PEEK_TIMEOUT_SECS` | `240` |
| `RUSTFS_OBJECT_DISK_READ_TIMEOUT` | `120` |
| `RUSTFS_OBJECT_DISK_WRITE_STALL_TIMEOUT` | `120` |
| `RUSTFS_INTERNODE_RPC_TIMEOUT_SECS` | `300` |
| `RUSTFS_INTERNODE_CONNECT_TIMEOUT_SECS` | `10` |
| `RUSTFS_INTERNODE_HTTP2_KEEPALIVE_TIMEOUT_SECS` | `60` |
| `RUSTFS_H2_KEEP_ALIVE_TIMEOUT` | `60` |
| `RUSTFS_OBJECT_LOCK_ACQUIRE_TIMEOUT` | `20` |
| `RUSTFS_OBJECT_LOCK_RPC_TIMEOUT_MS` | `10000` |

## Role `quotawatch` variables

Defaults are from `roles/quotawatch/defaults/main.yml`.

| Variable | Default | Purpose |
|---|---|---|
| `quotawatch_interval` | `5min` | Timer interval (`OnUnitActiveSec`) |
| `quotawatch_push` | `true` | Push the quota record into the `crfs-ops` bucket |
| `quotawatch_s3_port` | `{{ rustfs_server_port | default(9000) }}` | Local S3 port the push talks to |
| `quotawatch_creds_sops` | `{{ rustfs_creds_sops | default('') }}` | sops file with the S3 credentials; required when pushing |
| `quotawatch_box_name` | `{{ inventory_hostname }}` | Box name written to `~/cold/etc/box-name` and used in the unit |
| `quotawatch_units_watched` | `[rustfs.service]` | User units whose state the watch reports |

The role installs `corbet.cpmd.agent`, writes `~/cold/etc/s3-ops.env` when pushing, and enables
`crfs-quota.timer`, which runs `/usr/bin/python3 -I %h/cold/bin/crfs-agent quota [--push]`.

## Rendered environment file

`roles/rustfs/templates/rustfs.env.j2` writes `RUSTFS_*` keys from the variables above.

| Environment key | Source |
|---|---|
| `RUSTFS_VOLUMES` | `rustfs_server_cluster_nodes`, else `rustfs_server_datadirs` |
| `RUSTFS_ADDRESS` | `{{ rustfs_server_addr }}:{{ rustfs_server_port }}` |
| `RUSTFS_ACCESS_KEY` / `RUSTFS_SECRET_KEY` | `rustfs_root_user` / `rustfs_root_password` |
| `RUSTFS_CONSOLE_ENABLE` | `rustfs_console_enable` |
| `RUSTFS_TLS_PATH` | `rustfs_tls_path` (only with TLS) |
| `RUSTFS_STORAGE_CLASS_STANDARD` | `rustfs_storage_class_standard` (when set) |
| `RUSTFS_ERASURE_SET_DRIVE_COUNT` | `rustfs_erasure_set_drive_count` (when non-empty) |
| `RUSTFS_OVERRIDE_CPU_CORES` | `rustfs_override_cpu_cores` (when set) |
| `RUSTFS_OVERRIDE_MEMORY_BYTES` | `rustfs_override_memory_bytes` (when set) |
| `RUSTFS_TLS_RELOAD_ENABLE` | `rustfs_tls_reload` |
| `RUSTFS_DRIVE_TIMEOUT_PROFILE` | `rustfs_drive_timeout_profile` |
| `RUSTFS_DURABILITY_MODE` | `rustfs_durability_mode` (when set) |
| tolerance keys | `rustfs_tolerance_env` combined with `rustfs_tolerance_env_override` (when `rustfs_tolerance_tolerant`) |
| `RUSTFS_DRIVE_ACTIVE_CHECK_TIMEOUT_SECS` | `rustfs_drive_active_check_timeout_secs` (when set) |
| `RUSTFS_SCANNER_SPEED` | `rustfs_scanner_speed` |
| `RUSTFS_CHECK_UPDATE` | `rustfs_check_update` |
| `RUSTFS_OBS_LOGGER_LEVEL` | `rustfs_log_level` |
| `RUSTFS_OBS_LOG_MAX_TOTAL_SIZE_BYTES` | `rustfs_log_max_total_bytes` |
| `RUSTFS_OBJECT_DATA_CACHE_ENABLE` | `rustfs_object_data_cache` |
| `RUSTFS_RPC_SECRET` | sops value named by `rustfs_rpc_secret_sops_key` (when set) |
| `RUSTFS_REGION` | `rustfs_site_region` (when set) |
| extra lines | `rustfs_server_env_extra` |

TLS layout under `RUSTFS_TLS_PATH`: `rustfs_cert.pem`, `rustfs_key.pem`, `ca.crt`.

## `crfs-hostwatch` options

Installed by the `rustfs` role (`roles/rustfs/files/crfs-hostwatch.py`, Python standard library only). Any option
can be passed through `rustfs_hostwatch_options`; `--gate` is used by the unit's `ExecStartPre`.

| Option | Default | Purpose |
|---|---|---|
| `--host` | `127.0.0.1` | Address of the node's own S3/health listener |
| `--port` | `9000` | Port of that listener |
| `--data-dir` | none | Directory on the data filesystem for the disk probe |
| `--fence-file` | none | Fence marker file |
| `--status-file` | `/dev/null` | JSON status output |
| `--kill-cmd` | none | Command that kills the node |
| `--start-cmd` | none | Command that starts the node |
| `--active-cmd` | none | Command whose exit status 0 means the node runs |
| `--event-log` | none | Append decisions and unit changes to this file |
| `--event-log-max` | `1000000` | Rotate the event log at this many bytes |
| `--show-cmd` | none | Command that prints the systemd unit state for the event log |
| `--interval` | `2.0` | Main loop interval, seconds |
| `--tls-timeout` | `3.0` | TLS probe timeout, seconds |
| `--disk-every` | `5.0` | Seconds between disk probes |
| `--wedge-seconds` | `10.0` | Consecutive TLS-probe failure time that counts as wedged |
| `--start-grace` | `60.0` | No wedge decision this long after a start |
| `--min-fence` | `30.0` | Minimum fence time, seconds |
| `--max-fence` | `600.0` | Maximum fence time, seconds |
| `--flap-window` | `300.0` | A wedge within this time of re-admission doubles the fence time |
| `--healthy-disk-s` | `2.0` | A disk probe faster than this is healthy |
| `--healthy-probes` | `6` | Consecutive healthy disk probes before re-admission |
| `--slow-disk-s` | `3.0` | Agent: above this the reported weight drops |
| `--drain-disk-s` | `15.0` | Agent: above this the answer is `drain` |
| `--agent-port` | `0` | HAProxy agent-check port; `0` disables it |
| `--agent-bind` | `0.0.0.0` | Agent responder bind address |
| `--status-every` | `30.0` | Seconds between status-file writes |
| `--gate` | off | Exit 1 while fenced, 0 otherwise (start gate) |

Agent answers are `up 100%`, `up 40%`, `drain` and `down`. The watcher kills a wedged node, keeps it fenced, and
re-admits it after the configured healthy disk probes; the RustFS unit's `ExecStartPre` gate prevents
`Restart=always` from restarting it into a saturated disk.

## Helper scripts

All scripts are standard Python 3 with no third-party packages. They load the SigV4 client from the `corbet.cpmd`
collection installed next to this one (`../cpmd/roles/agent/files/crfs-agent.py`). `--env-file` files hold
`S3_ACCESS_KEY=` and `S3_SECRET_KEY=` lines.

### `scripts/s3check.py`

| Option | Default | Purpose |
|---|---|---|
| `--ca` | required | CA certificate |
| `--env-file` | required | Credentials file |
| `--endpoint` | required, repeatable | S3 endpoint URL |
| `--objects` | `100` | Number of objects |
| `--size` | `4194304` | Object size in bytes |
| `--max-bytes` | `1000000000` | Refuse a run whose traffic (2 x objects x size) would exceed this |
| `--workers` | `4` | Parallel requests |
| `--expect-drives` | `0` | Require this many online drives and no offline drive |
| `--expect-parity` | `0` | Require this standard-SC parity |
| `--health-path` | `/minio/health/ready` | Readiness path |

It checks readiness, reads `/rustfs/admin/v3/info`, then PUTs, GETs from another endpoint with sha256
verification, and deletes. It prints `S3CHECK-OK` or `S3CHECK-FAIL`.

### `scripts/bucket.py`

| Option | Default | Purpose |
|---|---|---|
| `--ca` | required | CA certificate |
| `--env-file` | required | Credentials file |
| `--endpoint` | required | S3 endpoint URL |
| `--bucket` | required | Bucket name |
| `--quota-bytes` | unset | Hard byte quota to set; omitted = do not change |
| `--show` | off | Show the current quota and stats |

Creates the bucket and, with `--quota-bytes`, sets a `HARD` quota through `/rustfs/admin/v3/set-bucket-quota`.

### `scripts/iam.py`

| Option | Default | Purpose |
|---|---|---|
| `--ca` | required | CA certificate |
| `--env-file` | required | Cluster admin credentials |
| `--user-env-file` | required | Application user credentials (`S3_ACCESS_KEY` = user name) |
| `--endpoint` | required | S3 endpoint URL |
| `--bucket` | required | Bucket |
| `--quota-bytes` | unset | Hard bucket quota; `0` clears the quota |
| `--policy` | `bucket-<bucket>` | Policy name |
| `--no-verify` | off | Skip the verification steps |

Steps: create bucket, optional quota, `add-user`, `add-canned-policy` (`s3:*` on the bucket and its objects),
attach the policy, then verify as the user (own-bucket PUT/GET/DELETE, refusal of another bucket, bucket listing).
It prints `IAM-OK` or `IAM-FAIL`.

### `scripts/replace.py`

Global options `--ca` (required) and `--env-file` (required); subcommands:

| Subcommand | Options | Purpose |
|---|---|---|
| `preflight` | `--endpoint` (required, repeatable), `--target` (required), `--max-unavailable` (default `1`) | Check that the survivors are ready and few enough drives are out |
| `status` | `--endpoint` (required, repeatable) | Print readiness, unavailable drives and `replacement-recovery` |
| `heal` | `--endpoint` (required), `--pool` (default `0`), `--set` (default `0`) | Start an erasure-set heal from a survivor |
| `wait` | `--endpoint` (required, repeatable), `--timeout` (default `600`), `--interval` (default `30`) | Wait until recovery finishes; prints `RECOVERED` or `NOT-RECOVERED-YET` |

Exit status: `0` condition met, `1` not met, `2` usage.

## Design notes

- Everything runs as `systemd --user`; the unit files live under `~/.config/systemd/user` and all data under
  `~/cold`. The unit assumes cgroup v1 on the host, where `MemoryMax` / `MemoryHigh` of a user unit are not
  enforced, so it carries `OOMScoreAdjust=300` instead. Directories are created `0700`.
- The RustFS unit is `Type=notify`, `Restart=always`, `RestartSec=10`, `TimeoutStopSec=30`. A distributed node
  reports ready only after quorum, so `start.yml` starts without blocking and `ready.yml` waits afterwards.
- Readiness uses `/minio/health/ready`; `/health` answers 200 before the object layer is ready.
- The `cluster.yml` rolling restart restarts one node, waits for its readiness, then waits until no node lists
  unavailable drives (`drain.yml`) before touching the next one.
- With `rustfs_binary_in_ram`, the unit copies the binary from disk to the private tmpfs at every start and
  verifies it against `rustfs_binary_sha256`; a mismatch fails the start.

## Integration with `corbet.cpmd`

`galaxy.yml` declares a dependency on `corbet.cpmd >= 0.1.0`. The code uses it in four places:

- `roles/rustfs/tasks/tls.yml` includes `corbet.cpmd.tls` to issue the per-node leaf.
- Both roles read secrets through the `corbet.cpmd.sops` lookup filter.
- `roles/quotawatch/tasks/main.yml` includes `corbet.cpmd.agent`.
- `playbooks/replace.yml` imports `corbet.cpmd.bootstrap` for the new account.

No other sibling collection is referenced by this repository's code. `tools/set-namespace <new>` rewrites the
fully qualified names of the collections listed in the script and the namespace in `galaxy.yml`.

## Build and test

The collection metadata is in `galaxy.yml` (namespace `corbet`, name `crfs`, version `0.1.0`,
`requires_ansible >= 2.16.0` in `meta/runtime.yml`). Build and install with the standard commands:

```sh
ansible-galaxy collection build
ansible-galaxy collection install git+https://git.corbet.ch/corbet-infra/crfs.git
```

Tests are standalone scripts (there is no CI configuration in the repository):

| Test | Command | What it checks |
|---|---|---|
| `tests/fixture/test-envfile.py` | `python3 tests/fixture/test-envfile.py` | Renders `rustfs.env.j2` with plain Jinja2: the tolerance bundle is off by default, renders when enabled, overrides win, the durability mode is separate, and the start gate / watchdog unit options appear as expected. Needs `jinja2` and `PyYAML`. |
| `tests/fixture/test-hostwatch.py` | `python3 tests/fixture/test-hostwatch.py` | Drives the watchdog state machine against a fake node: wedge detection, fence file, start gate, re-admission and fence-time doubling. Standard library only. |

`tools/leak-scan.sh [PATTERNS_FILE]` is a pre-push check for private material. The built-in checks refuse
private-key blocks, age/sops material and, when `gitleaks` is installed, gitleaks findings; an optional patterns
file lists extra identifiers to reject.

## Design direction

Design decisions for the system this repository is part of.

- nixs3 deploys S3 gateways and mounts; cvgw, crfs, cswd and cjfs hold the code.

## License

LGPL-3.0-or-later (`LICENSE`, plus the GPL-3.0 it refers to in `COPYING`). The `rustfs` role's variable names follow
[ricsanfre/ansible-role-minio](https://github.com/ricsanfre/ansible-role-minio) (MIT) where a counterpart exists; see
`roles/rustfs/README.md`.
