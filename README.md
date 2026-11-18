# Ballast POC: two-site PostgreSQL HA kit

Proof of concept for *Ballast: Two-Site PostgreSQL HA Kit, Technical Specification* (2026-11-17).
It builds the spec's own first phase, "the lab and chaos harness come first": a three-node
Compose lab with the real component stack, the `ballast` CLI, the witness notifier, the
probe writer and data-loss checker, and the failure-mode matrix as pytest scenarios.

| Component | Version in the lab |
| --- | --- |
| PostgreSQL | 18.7 (PGDG, Ubuntu 24.04) |
| pg_auto_failover | 2.2 (`postgresql-18-auto-failover` 2.2-4) |
| pgBackRest | 2.60.1, repo 1 encrypted `aes-256-cbc` |

## Quick start (Windows, Docker Desktop)

```powershell
cd ballast
python -m venv .venv; .\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\ballast.cmd up                       # validate, build, converge, stanza, first backup, notify test
.\ballast.cmd status
.\ballast.cmd chaos smoke              # F01 F02 F03 F07
.\ballast.cmd chaos all
```

On Linux or macOS use `.venv/bin/python cli/ballast.py <command>`. From cached images,
`ballast up` converges a fresh cluster in about 35 s.

## What is in the POC

| Spec item | Status | Where |
| --- | --- | --- |
| 3-node topology: db1, db2, witness (monitor + backup repo 1) | Built | `lab/docker-compose.yml`, `lab/image/` |
| `ballast_protection_mode` availability / performance | Built (replication-quorum per node) | `cli/ballast.py` `converge_modes` |
| `ballast_failover_mode` manual (priority 0) / auto | Built | same |
| Baseline GUCs, checksums, slot cap, TLS 1.3, scram, subnet-scoped `pg_hba` | Built | `lab/image/conf/` |
| WAL archiving + full/diff backups to encrypted repo 1 | Built | `pgbackrest.conf.tmpl` |
| PITR into a scratch instance on the witness + `pg_amcheck` | Built | `ballast restore` |
| Notifier: `BallastPrimaryUnreachable` (lag, promote command), `BallastFailoverOccurred`, `BallastSyncDegraded`, `BallastMonitorDown` from data nodes, repeat, resolved | Built | `lab/image/bin/ballast-notifier` |
| Channels: telegram, email, whatsapp (relay), webhook | Built; in the lab all are redirected to a sink | same, `ballast-sink` |
| Dead-man's switch heartbeat | Built (pings); alerting on missing pings is the external service's job | same |
| CLI: validate, up, status, switchover, promote, backup, restore, notify test, audit, chaos | Built | `cli/ballast.py` |
| Inventory validation rules (section 10) | Built + unit tests | `tests/unit/` |
| Probe writer at 50 writes/s + acknowledged-ID data-loss checker | Built | `lab/image/bin/ballast-probe` |
| Chaos scenarios | F01-F04, F06-F08, F14, F17, F18 | `tests/chaos/test_matrix.py` |

### Not built (and why)

- **Ansible roles / prod profile provisioning.** Ansible isn't available on the Windows dev box, and the spec puts it after the lab. `ballast up` validates a prod inventory and stops.
- **Repo 2 (S3/Garage), backup-from-standby, pgBackRest TLS server.** In the lab, repo 1 is a Docker volume shared by all three containers instead of a TLS server on the witness. Backups run on the primary.
- **TOTP one-click promote page (F20), `promote --force` (witness lost).** `--force` enforces the fencing flag, then refuses: promoting outside the monitor needs a design for how the keeper and monitor reconcile afterwards.
- **Prometheus rules, Grafana dashboard, Alertmanager.** The notifier sends directly. The alert names and message contents match the spec.
- **F05, F09-F13, F15, F16, F19.** `tc netem` (F13) is unavailable in the WSL2 kernel.
- **Lab relaxation:** pg_auto_failover's internal roles use `trust` over TLS (the audit flags them as WARN). The app role uses scram-sha-256.

## Chaos results (measured 2026-11-17, lab on a 4-vCPU / 4 GB Docker Desktop VM)

Monitor timeouts at upstream defaults (unhealthy 20 s, demote 30 s). Probe writer at 50 writes/s, synchronous commit.

| ID | Scenario | Result | Measured | Spec criterion |
| --- | --- | --- | --- | --- |
| F01 | Primary postmaster `kill -9` (auto mode) | **Flaky** | 3-5 s write gap, 0 lost; failed over in 1 of 2 runs | No failover, writes < 30 s |
| F02 | Primary host lost (auto) | Pass | 51-53 s write gap, 0 lost | < 60 s, 0 lost |
| F03 | Standby host lost | **Fail** | Writes blocked 19.7 s; `wait_primary` after 21 s | Never block > 5 s |
| F04 | Witness lost | Pass | 0 s write gap, no role change, `BallastMonitorDown` at 39 s | Writes continue, alert |
| F06 | Primary-standby link cut, monitor reachable | **Fail** | Writes blocked for the full 60 s cut; monitor never dropped sync | Writes continue |
| F07 | Planned switchover | Pass | 1.4 s write gap, 0 lost | < 10 s, 0 lost |
| F08 | Old primary rejoins | Pass | Streaming 5.4 s after start, via `pg_rewind`, checksums on | < 5 min |
| F14 | `DROP TABLE` then PITR | Pass | Restored 1000/1000 rows in 10 s, `pg_amcheck` clean | Table restored |
| F17 | Primary lost, manual mode | Pass | All 3 channels at 40 s; no self-promotion in 90 s; writes 35 s after `ballast promote`; 0 lost | < 90 s, < 60 s, 0 lost |
| F18 | 30 s blip on primary, manual | Pass* | No role change, writes resume 4-7 s after the link returns, no self-demotion | *No alert fired: see finding 6 |

Rerun with `ballast chaos all`. Each run writes its measurements to `tests/chaos/results.json`.

## Findings for the spec

1. **Manual mode cannot be registered at priority 0 (section 6).** The monitor never makes a priority-0 node the first primary, so a cluster created that way deadlocks during bootstrap. Fix used here: create nodes with their inventory priorities, then converge to 0 once the cluster has formed. A rebuilt standby can join at 0 because a primary already exists.
2. **`pg_autoctl perform promotion` reports failure on success when the old primary is dead (F17).** Its client waits for the old primary to report `demoted` and exits 12 after about 90 s, even though the standby was promoted 31 s after the command. `ballast promote` calls the monitor's `pgautofailover.perform_promotion()` directly and waits on its own.
3. **Losing the standby blocks writes for about 20 s in availability mode (F03).** Sync is dropped only after `node_considered_unhealthy_timeout` (20 s). Meeting "never block > 5 s" means lowering that timeout, which also makes auto failovers trigger sooner on network blips. These are coupled trade-offs, and the spec treats them as independent.
4. **A cut primary-standby link with the monitor reachable blocks writes indefinitely (F06).** Both nodes keep reporting healthy to the monitor, so it never assigns `wait_primary`. This contradicts the spec's Maximum Availability mapping (Data Guard drops to async after `NET_TIMEOUT`). Ballast needs its own detector, for example: primary reports no streaming standby for N seconds → force `wait_primary`. Alternatively, document it as a known gap.
5. **In auto mode a postmaster crash can cause an immediate failover (F01).** The keeper reports "Postgres not running" before restarting it, so the monitor marks the node unhealthy at once. Because the keeper cooperates with the demotion, `demote_timeout` is skipped and the failover takes about 1 s. Data is safe, but "no failover" is not guaranteed. The F01 pass criterion should be "0 lost, writes < 30 s".
6. **F18 conflicts with the 30 s `BallastPrimaryUnreachable` threshold.** Detection takes about 10 s plus the 30 s threshold, so a 30 s blip never alerts. Either the expected behaviour ("alert then resolved") or the threshold has to change. Also measured: during a 30 s blip the old primary does not self-demote, because it still sees a walsender until `wal_sender_timeout` (30 s) expires.
7. **F02 is close to its target.** 51-53 s against < 60 s, made up of about 20 s detection and 30 s `primary_demote_timeout`. CI noise could push it over. Consider `primary_demote_timeout` 20 s, or a 75 s target.
8. **Joining a standby can wait about 4.5 min on an idle primary.** pg_autoctl's `pg_basebackup` asks for a spread checkpoint. `ballast up` issues a `CHECKPOINT` on the primary while a node clones; `ballast rebuild` will need the same.
9. **Container-only gotchas, for the CI lab:**
   - Setting `XDG_RUNTIME_DIR` makes pg_autoctl write and read its PID file at different paths, so a newly created node exits.
   - After `docker kill` + `docker start`, pg_autoctl gets the same PID 7, finds its own stale pidfile and refuses to start. Fixed with tmpfs `/tmp`. On hosts, use systemd `RuntimeDirectory=`.
10. **Version drift:** PGDG now ships 18.7 and pgBackRest 2.60.1. The spec names 18.6 and 2.60.0.

## Layout

```
ballast/
├── ballast.cmd                 # Windows launcher for cli/ballast.py
├── cli/ballast.py              # single-file CLI; also the chaos harness's lab driver
├── compatibility.json          # machine-readable matrix that `latest` resolves through
├── examples/                   # lab inventory, spec's prod inventory, vault shape
├── lab/docker-compose.yml      # witness, db1, db2, probe, sink
├── lab/image/                  # node image, entrypoint, notifier, probe, sink, configs
└── tests/
    ├── unit/test_validate.py   # inventory validation rules
    └── chaos/test_matrix.py    # failure-mode matrix
```
