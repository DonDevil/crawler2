# Two-machine Scylla topology and reliability (Current Phase 5)

> The measurement scripts and result files named below were removed from the repository with the benchmark folders; the figures are kept as recorded.

Status: **Option A decided by the owner on 2026-12-02 (single node on NitKit, RF=1; RF=3 later, see [rf3-migration.md](rf3-migration.md)).** Nothing in this document
changes the running system. Facts marked *(measured)* were observed in this window; *(not tested)* means no evidence exists yet.

## 1. Position

Two physical machines exist: **NitKit (M2)** and **Dhanush-Ubuntu (M1)**. They are two failure domains, not three. The three-host RF=3
qualification (`benchmarks/p5-3node/evidence/r3/`) is **historical evidence**; M3 is gone and **no RF=3, no three-node fault tolerance and
no high availability is claimed** for the current deployment. The goal is a stable, honest, recoverable deployment.

## 2. Facts that drive the decision

| Fact | NitKit | Dhanush |
|---|---|---|
| CPU / RAM | 12 threads, 15 GiB (9.9 GiB available) *(measured)* | not measured by M2 |
| Disk | NVMe, root 147 GB, 52 GB free *(measured)* | root 97 % full, 4.2 GB free; `/mnt/data` ext4 112 GB free (reported by M1) |
| Network | Wi-Fi only; Ethernet has no carrier *(measured)*; DHCP address `192.168.29.226`, changes with the network | Wi-Fi (reported earlier); address also changes |
| Holds today | the only secured Scylla (`crawler2-scylla-1`, 1.9 GB data, 1.28 GiB RSS), Redis, MinIO, Qdrant | crawler workers, its own plaintext dev Scylla, FilmHub tests |
| Operator | works from several networks; no stable IP | same |

Both machines are on Wi-Fi in changing locations. Any design that needs the two machines to talk continuously (replication, gossip)
inherits that: a network change breaks both the node's address (certificate SAN) and the peer link.

## 3. Options

| Option | Topology | What survives | What does not |
|---|---|---|---|
| **A. Single node on NitKit, RF=1, off-box backups to Dhanush** | one Scylla; crawler reaches it over TLS | NitKit disk loss: restore from the backup on Dhanush (RPO = backup age) | NitKit down or off-network: no database, crawler must pause. Hard kill: periodic commit-log can lose the last ~10 s of acknowledged writes (accepted limitation) |
| B. Two nodes, RF=2 (NTS, one DC, two racks) | one node per machine | One machine's disk loss without a restore. With **CL=ONE**, writes and reads continue with one node down (hints replay later) | **QUORUM needs both replicas (2 of 2)**: with either machine down, QUORUM reads and writes fail. So RF=2 + QUORUM is *less* available than a single node (twice the failure points). Weaker CLs trade away consistency: a read at ONE can be stale until repair |
| C. Two nodes, RF=1 (sharded, no replication) | data split across machines | nothing extra | Either machine down makes part of the data unavailable and no copy exists. Worse than A |
| D. Single node on Dhanush | one Scylla on M1 | — | M1 root is 97 % full and runs the crawler workers; the current data and secured deployment live on NitKit. No advantage |

Not considered: a third small node (not available). It would change the answer: three nodes at RF=3 allows QUORUM with one down.

## 4. Recommendation: **Option A**, with explicit limits

* **Scylla stays on NitKit only, RF=1** (`SimpleStrategy` today; harmless on one node. If a second DC/node is ever added, switch to
  `NetworkTopologyStrategy` before adding it).
* **No second node.** A second node gives data redundancy against NitKit's disk but at the price of QUORUM unavailability on either outage
  (or CL=ONE and stale reads). Backups give the same disk-loss protection with a clear RPO and no availability penalty.
* **Commit-log sync stays periodic** (decision 3.5 of the brief): the cost of batch mode is write latency on every acknowledged write;
  the benefit would be removing the ~10 s window on a hard kill. The RF=2 SIGKILL test showed replica-local loss repaired from another
  replica; on a single node there is no other replica, so the window is a real, **accepted** single-node limitation (graceful stop: no loss;
  SIGKILL of the single node: four acknowledged items lost in the earlier test). Revisit only on a separate evidence-based decision.
* **Consistency levels:** the application keeps its current settings. On one node they are equivalent; do not change them to chase
  numbers.

### Failure behaviour (what to expect)

| Event | Result | Evidence |
|---|---|---|
| NitKit Scylla graceful restart | brief unavailability (cutover restart: serving in about 16 s); no loss | *(measured)* 2026-12-02, plus earlier graceful-stop tests |
| Hard kill / power loss of NitKit | restart replays the commit log; up to the last ~10 s of acknowledged writes may be missing | earlier SIGKILL test (accepted limitation) |
| NitKit off the network (Wi-Fi change, DHCP address change) | database unreachable from Dhanush; TLS verification fails if the address is not in the SAN until the certificate is reissued (`deploy/ops/post-boot-check.sh`) | procedure exists; the cert has the current address |
| NitKit disk loss | restore from the Dhanush copy of the backup; loses data after the backup | restore verified for 3 keyspaces (§10 of the report); **no backup schedule exists yet** |
| Dhanush down | NitKit Scylla unaffected; the crawler stops, queued work stays in Redis (on NitKit) | by design; *(not tested on the secured node)* |

### Can the crawler run safely during a Scylla outage?

By design the crawler treats a storage failure as retryable, keeps the lead and retries (`StorageUnavailableError` is retryable, the
outbox pattern keeps events until published), and the frontier lives in Redis. Evidence so far: the retry path was exercised on the
isolated nodes (retry trace, outage qualification with graceful stop: 0 loss) and **not** against the secured live node over the LAN
*(not tested)*. Until that is run, the supported statement is: **pause the crawler before planned database maintenance**; unplanned
outage behaviour is expected to be retry/backoff without data loss but is unverified on this deployment.

### Resource conflict between database and crawler

On NitKit Scylla uses about 1.3 GiB of 15 GiB RAM and ~1 % CPU idle; Redis ~255 MiB, MinIO ~335/512 MiB (near its container limit),
Qdrant ~110 MiB *(measured at idle)*. There is headroom. The crawler's heavy work (browser workers) runs on Dhanush, so it does not
compete with Scylla on NitKit. Peak behaviour under a long crawl was not measured; the Redis/MinIO limits are the first constraint to watch.
Dhanush must not host the database: its root partition has 4.2 GB free.

## 5. Backup and recovery strategy required (gaps)

1. **Scheduled snapshot** of the keyspaces (`crawler2`, `fingerprinter`) plus schema, with a manifest of SHA-256, copied to **Dhanush
   `/mnt/data`** (a different machine and disk). Procedure used for the pre-migration backup: `nodetool snapshot`, tar of snapshot
   directories, `DESCRIBE KEYSPACE` dump, checksums.
2. **Verify** each backup by restoring into a throwaway container and comparing per-table counts (done once: 135 tables, 0 mismatches).
3. **RPO/RTO are not defined and not measured**; the owner must set targets. Restore of the 1.1 GB set took minutes (not timed).
   Until a schedule exists, RPO is "since the last manual backup".
4. MinIO objects, Redis data and the Qdrant index are **not** covered by the Scylla backup; the existing `crawler2.ops` backup covers
   MinIO objects, Redis stays an open owner decision.
5. A backup stored only on NitKit does not protect against NitKit loss. The Dhanush copy is mandatory for the claim "recoverable".

## 6. Decisions requested from the owner

1. Confirm Option A (single node on NitKit, RF=1, backups on Dhanush).
2. Set an RPO target and a backup interval (for example daily), so that a schedule can be implemented.
3. Accept that the database and Redis frontier depend on NitKit's availability and network.

## 7. What was not done

No second node was deployed, no replication setting was changed, and no two-machine failure test was run: the selected design has
one node, so the meaningful tests are backup/restore (done once), a crawler run from Dhanush against the secured node (M1, pending)
and an outage test from Dhanush (not run).
