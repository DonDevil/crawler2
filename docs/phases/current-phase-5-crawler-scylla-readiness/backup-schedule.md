# Scheduled Scylla backup (Current Phase 5)

Status: **tooling built and tested 2026-12-02 (M2); schedule NOT installed, interval and off-box target undecided.**

## What exists

* `deploy/ops/scheduled-backup.sh run|check`, settings in `deploy/ops/backup.conf` (git-ignored; template `backup.conf.example`; nothing hardcoded).
* `run`: flush + snapshot via the Scylla REST API (the existing `crawler2-backup create`), SHA-256 manifest, verify, **clear the node-side snapshots**,
  optional off-box `rsync` over ssh (`REMOTE=user@host:/path`), retention (`KEEP_LOCAL`, `KEEP_REMOTE`), `status.json` (time, tag, bytes, seconds, off-box result). Exit codes: 1 verify failed, 3 already running, 4 off-box failed.
* `check`: exit 1 if the newest verified backup is older than `MAX_AGE_HOURS` or missing (the RPO alarm).
* Credentials: a **read-only role** (`crawler2_reader`), password read from its file, placed in a 0600 `cqlshrc` copied into the container for the run and removed afterwards. Not the admin role; nothing secret in argv, logs, status or the set.
* `deploy/ops/systemd/`: user-unit templates for the backup and the freshness check (`OnCalendar` is the interval). Not installed. User timers only run while the user is logged in unless `loginctl enable-linger` is set (currently `Linger=no`).

## Evidence (live node, 2026-12-02, `crawler2` 76 tables + `fingerprinter` 47 tables)

| Check | Result |
|---|---|
| `run` (local only) | 1 045 946 989 bytes, 1796 files, **7 s**, verify ok |
| Node-side snapshots after the run | 0 left |
| Secret scan of the set (reader password text, `password =`, private keys) | none |
| Restore into the scratch node (renamed keyspaces) | **64 s**; 123 of 123 tables present; per-table `count(*)` live vs restored: **0 differences** |
| Negative control: one byte flipped in a copy of an SSTable | `crawler2-backup verify` reported `ok: false` |
| Negative control: status 48 h old | `check` failed (exit 1) |

Limits: a quiescent node (no crawler writing) was backed up; counts were compared, not row contents. The restore used a plain scratch node, not a TLS+auth node.
The **off-box copy was not exercised** (no target configured). Redis, MinIO and Qdrant are not covered. RPO and RTO targets are not set; measured: backup 7 s, restore 64 s at this size.
DESCRIBE works with the reader role; the reader cannot SELECT `fingerprinter` (correct), which is why the restore comparison used each keyspace's own app/reader role.

## Decisions needed

1. Backup interval (this is the RPO) and `MAX_AGE_HOURS`.
2. Off-box target (for example Dhanush `/mnt/data/backups/crawler2`), which needs an ssh key from NitKit to Dhanush that M1/the owner provides; no key was created.
3. Install the timers and whether to enable linger.
