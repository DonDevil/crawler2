# Scheduled Scylla backup (Current Phase 5)

Status: **deployed 2026-12-02 (M2). Daily timer and hourly freshness check installed on NitKit, linger enabled; first off-machine copy to Dhanush made and checksum-verified there. The isolated restore from the OFF-MACHINE copy is not yet done (see Restore below).**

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

## Deployed configuration (decisions by the owner, 2026-12-02)

| Item | Value |
|---|---|
| Schedule | `crawler2-backup.timer` daily 03:30 (user unit, `Persistent=true`, so a missed run happens at next start); `crawler2-backup-check.timer` hourly |
| Alert | the check fails when the newest **successful** backup is older than 26 h. A failure of either unit starts `crawler2-backup-alert.service` (journal line at priority err with the commands to inspect, plus a desktop notification if a session exists). Look at: `systemctl --user --failed`, `journalctl --user -u crawler2-backup.service -n 50` |
| What counts as success | local verify ok **and**, because `REMOTE` is set, the receiver on Dhanush recomputed every SHA-256 in `MANIFEST.json` and answered OK. A local archive alone never refreshes `last_success_utc` (negative control below). `status.json` also keeps `last_attempt_*` |
| Reboot / no login | `loginctl enable-linger` is on (`Linger=yes`), timers are enabled; not yet proven by a reboot |
| Destination | Dhanush `/mnt/data/backups/crawler2` (separate ext4 partition `/dev/nvme0n1p9`, mode 0700, owner `dhanush`) |
| Transfer | dedicated key `~/.ssh/c2backup/id_ed25519` (no passphrase, 0600, never in Git), host key pinned in `~/.ssh/c2backup/known_hosts` (fingerprint matched what Dhanush reported). On Dhanush the key is `restrict,command="/usr/local/sbin/c2-backup-recv"`: it can only rsync-push (write-only, jailed by rrsync), `verify <tag>`, `list`, `prune <n>` (n >= 3, verified sets only). Source: `deploy/ops/c2-backup-recv.py` |
| Retention | local 7 sets, remote 14 verified sets (about 1 GB each; `/mnt/data` had 43 GB free). The receiver refuses to prune while fewer than 3 verified sets exist, so the "remote prune failed" warning in the first runs is expected, not an error. Nothing overwrites an existing set (each has a UTC tag) |
| Address changes | the Dhanush address is DHCP: edit the one `REMOTE=` line in `deploy/ops/backup.conf` (git-ignored). The pinned host key uses `HostKeyAlias`, so it does not depend on the address |
| Rotation / revocation | rotate: `ssh-keygen -t ed25519 -f ~/.ssh/c2backup/id_ed25519.new`, install the new line on Dhanush, test `list`, swap files, delete the old line. Revoke immediately: delete the one line from Dhanush `~/.ssh/authorized_keys` (the key then has no access to anything) |

### Evidence (2026-12-02)

| Check | Result |
|---|---|
| Run with `REMOTE` set | set `bk20261202T115239Z`, 1,045,226,162 bytes, 1616 files, 257 s over Wi-Fi, remote verify `OK ... (1616 files)`, `check` OK |
| Key confinement (M2, from NitKit) | `id` and `cat /etc/passwd` refused (exit 126); reading the destination back with rsync refused ("reading from write-only server is not allowed"); `list` works |
| Receiver unit tests (scratch directory) | verify ok; one flipped byte gives FAIL; `bash`, `ls`, `verify ../etc`, `prune 2` refused; prune keeps the newest verified sets |
| Alert unit | started by hand, journal line written (the end-to-end failure path, a real failed backup, has not been exercised) |

### Not verified

* **Restore from the off-machine copy.** The write-only key cannot read the copy back, by design. The off-machine set was verified by checksum on Dhanush and is byte-identical in manifest to the local set, but an isolated restore has only been done from the local set (64 s, 123/123 tables). To close this, someone with a read path on Dhanush must hand the set to NitKit (an administrative copy, not this key) and restore it into a scratch node.
* A real timer-triggered run and a reboot with the timers.
* Redis (AOF + RDB in the `redis-data` volume), MinIO (`minio-data`, objects) and Qdrant (`qdrant-data`) are **not** covered by this backup. Proposed, not implemented: Redis `BGSAVE` then copy `dump.rdb`; MinIO `mc mirror` to the same destination; Qdrant snapshot API. Each needs its own verified restore before being called a backup.
