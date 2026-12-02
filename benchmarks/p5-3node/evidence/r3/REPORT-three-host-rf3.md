# Three-physical-host ScyllaDB RF=3 qualification (2026-12-02)

Cluster `p5-three-node-qual` (fresh data dirs; the earlier RF=2 and bridge clusters were not reused). Isolated test cluster, own ports (7100/7101/29142/10100/9280), the live `crawler2-scylla-1` and `scylla-tls-xhost` were never touched. No firewall change; no persistent kernel setting.

## 1-8 Identities and topology
| | M2 NitKit | M1 Dhanush-Ubuntu | M3 HDD-Ubuntu |
|---|---|---|---|
| LAN IP / rack / DC | 192.168.29.226 / r2 / dc1 | 192.168.29.126 / r1 / dc1 | 192.168.29.225 / r3 / dc1 |
| CPU | i5-11400H, 12 threads | Ryzen 7 7435HS, 16 threads | i5-11400H, 12 threads |
| RAM | 15 GiB | 15 GiB | 15 GiB |
| Data disk | NVMe `/` (nvme0n1p7) | NVMe `/mnt/data` (nvme0n1p9), root disk is 97 % full so not used | **external USB HDD**, ROTA=1, ext4, `/dev/sda2` (root); data dir confirmed on it |
| Container | `p5r3-m2` | `p5-rf3-n1` | `p5-rf3-n3` |
| AIO nr / max (at start) | 204104 / 1048576 | 65536 / 1048576 | 65536 / 1048576 |

Scylla 6.2.3-0.20250119.bff9ddde1283 (`scylladb/scylla:6.2.3`, digest sha256:a9d90408...289c, developer mode, `--smp 1`, container 2 GB / Scylla 1536M on M1 and M2, 3 GB / 2200M on M3). GossipingPropertyFileSnitch, NetworkTopologyStrategy, LAN addresses advertised (no Docker-only address), seed = M2 only, nodes joined one at a time (M2, then M1, then M3). Wi-Fi LAN.

AIO: M1 and M3 `fs.aio-max-nr` had been raised at runtime to 1048576 (not persisted); all three machines verified before start.

## 9-10 Schema, TLS and auth
`p5q` NTS dc1:3, table `kv(id int PK, payload text)`; `system_auth` altered to dc1:3 and repaired before any role was created. Internode TLS (`internode_encryption: all`), client TLS verified against a test CA with SAN = node LAN IP, PasswordAuthenticator. The built-in superuser password was rotated by M2 (new value only in M2's git-ignored `secrets/p5-3node/r3/creds.env`). M1 and M3 each created their own read role (`p5m1reader`, `p5m3reader`) locally with the built-in login before the rotation, so no secret crossed the session channel. After rotation the default login is refused. Not done: client-certificate auth, certificate rotation. Test certificates are valid until 2026-12-04.

Note: during setup M2's own admin helper printed the first 22 hex characters of a superuser password into M2's local tool output; the password was rotated again immediately without printing. It was not sent to peers or written to a file.

## 11 Formation (`A-formation.txt`)
3/3 UN at 192.168.29.126 r1, .225 r3, .226 r2; one datacenter; one schema version; `system.peers` agrees on DC/rack; join of M1 and M3 without error (only a transient connection-dropped log line during join).

## 12-14 Dataset and readback (`B-rf3-write-read.txt`)
3000 rows (ids 0..2999, payload `payload-NNNNNN-<sha256(id)[:24]>`) written at QUORUM: 3000 ok, 0 failed, p50 5.7 ms, p95 111.5 ms (Wi-Fi). QUORUM readback by M2: 3000 found, 0 missing, 0 corrupt, sha256 prefix `8f2f55261d187488`.
Independent readback by M3 (role `p5m3reader`) and M1 (role `p5m1reader`) with the same `qual.py`: CL=ONE against its own host only, and QUORUM across all hosts, 3000/3000, 0 errors, same checksum. Replica-local check on each host after `nodetool flush p5q`: one sstable, 3000 distinct ids = range(3000) (M2, M1 and M3 each, via `scylla sstable dump-data`, in addition to the CQL readbacks). `nodetool getendpoints` returns all three hosts.

## 15 One-node failure (`C-one-node-failure.txt`)
M3 stopped gracefully (5.5 s, exit 0). With M3 down: 2 nodes UN, QUORUM write 1000/1000 (ids 3000..3999). QUORUM read of 4000 ids: first run found 3998 with 2 `ReadTimeout` errors (0 missing, 0 corrupt) , two repeats 4000/4000 with 0 errors; the timeouts are recorded as observed (a Wi-Fi, node-just-down window), not hidden. M3 restarted: UN in 35 s, schema agreement. Its load rose from 394.86 KB to 501.71 KB without any repair (hinted handoff); CL=ALL read 4000/4000, sha256 prefix `c7aa58d6c181ddaa`; M3 CL=ONE local read 4000/4000 same checksum and local sstable ids = range(4000). Only M3 was taken down; a second node was not repeated for the single-node case. A graceful stop only; a hard kill was not repeated on this cluster (see the earlier RF=2 SIGKILL finding in the Phase 5 report §18).

## 16 Two-node failure (`D-two-node-failure-recovery.txt`)
M3 and M1 stopped gracefully (5.2 s and 3 s, exit 0); only M2 UN. QUORUM write 0/20 and QUORUM read 0/20 failed with `NoHostAvailable` (the expected boundary; not data loss); CL=ONE read of 100 rows on M2 returned 100/100. Both restarted: M1 UN in 11 s, M3 in 37 s; 3 UN, one schema version.

## 17 Recovery and repair
`nodetool repair p5q` (full, sequential, 1 range) took 9 s. Final: CL=ALL 4000/4000 and QUORUM 4000/4000, 0 errors, sha256 prefix `c7aa58d6c181ddaa`.

## 18 Resource usage (`J-resources-m2.txt`)
M2 node ~0.6 % CPU idle, data dir 707 MB; AIO 255130 of 1048576 on M2; M1 aio-nr 116562 of 1048576 after the node started; no OOM, no host starvation reported on any machine; live crawler services on M1 stayed up.

## 10 Application integration (`E-m2-independent-app-readback.txt`, M1's `M-app-integration-3host-readback.json`)
Run `p5r3-app-20261202T022041Z` by M1 on the real crawler2 code against `c2_p5r3` (NTS dc1:3), contact points all three hosts, TLS verified with hostname check, PasswordAuthenticator with role `p5m1reader` (ALL on `c2_p5r3` only; no CREATE KEYSPACE). Migrator applied V001-V013 (74 tables, max migration 13). FilmHub only, 4 seeds, 80 claims bounded: 77 ok, 3 http_error, 0 lost, 0 tracebacks. M2's independent QUORUM readback with the admin role matches M1's counts exactly: attempts_by_correlation 80 (TTL 2 592 000 s = 30 d), navigation_by_link_v2 80, review_candidates 29, links_by_page_version 3198 (method GET 84, POST 7, null 3107). **Limitation:** no attempt_number 2 (multi-attempt correlation) was produced on this cluster within the 80-claim bound; the retry trace was shown on earlier clusters only. The app run used a role with ALL on the keyspace, not the least-privilege app role.

## 19 Errors and limitations
- Wi-Fi network, M3 on a USB HDD, developer mode, `--smp 1`; latencies are not a performance baseline.
- Commit-log periodic sync: only graceful stops were tested on this cluster.
- One test per failure type; only M3 was stopped alone; M1 and M2 were not tested individually as the single failed node.
- Tablets/Raft topology warnings in the log (`closed_error` while refreshing tablet load stats) while peers were down; transient.
- Superuser rotation hit one syntax error first (`ALTER ROLE ... WITH PASSWORD = ...` is needed), then the helper mishap above.
- No client-cert auth, no certificate rotation, no firewall test, no live-node migration. The live node remains plaintext.
- Replica-local verification used both CQL ONE-on-own-host and sstable key-sets; the sstable check alone is not the evidence.

## 20 Identifiers
crawler2 M2 base commit `f1a36f7`; M1 checkout `734039c` (then pushed app files); `deploy/three-node/node.sh` sha256 prefix `88a892830a1ba6d4`; qual.py in `benchmarks/p5-3node/`; node containers started with `NAME=... LAN_IP=... RACK=... DATA_DIR=... SEEDS=192.168.29.226`.

## Verdict
The three-physical-host RF=3 qualification passed on the points above. Phase 5 is not closed automatically; the other open items in the Phase 5 report §18 are unchanged.
