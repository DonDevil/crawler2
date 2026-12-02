# Closure report: three-physical-host ScyllaDB RF=3 qualification (2026-12-02)

Consolidated by M2 (NitKit) from its own evidence plus final reports from M1 (Dhanush-Ubuntu) and M3 (HDD-Ubuntu). Anything a machine did not personally observe is marked. Details and numbers: `REPORT-three-host-rf3.md` and the evidence files beside it.

## Verdict
**Passed** for the required scenarios on the stated small, single-run scale: three physical hosts, one Scylla 6.2.3 node each, one RF=3 cluster, TLS and auth on, CQL data verification, one-node failure, two-node QUORUM boundary, restart, repair, independent readback, application integration. **Not production readiness; Phase 5 is not closed** (other items remain open, see §6).

## 1. What was done
| Step | Result | Observed by |
|---|---|---|
| AIO check on all three | max 1048576 on all (M1/M3 raised at runtime earlier, not persisted); nr 204104 / 65536 / 65536 before start | each host |
| Formation (M2, then M1, then M3, fresh empty data dirs, seed M2) | 3/3 UN, dc1, racks r2/r1/r3, one schema version, LAN addresses | M2, M1, M3 |
| TLS + auth | internode `all`, client TLS verified (SAN = LAN IP), superuser rotated, default login refused, `system_auth` RF=3 repaired | M2 |
| RF=3 data | 3000 rows QUORUM, 0 failed; sha256 prefix 8f2f55261d187488 from M2, M1, M3 independently | all |
| Replica-local | each host: 1 sstable, 3000 distinct ids, plus CL=ONE on own host 3000/3000 | all |
| One node down (M3 graceful) | QUORUM write 1000/1000; QUORUM read 4000: 1st run 3998 + 2 ReadTimeout, then 4000/4000 twice; catch-up without repair; CL=ALL 4000/4000 c7aa58d6c181ddaa; M3 local 4000 | M2, M3 |
| Two nodes down (M3 + M1) | QUORUM write/read 0/20 NoHostAvailable (expected); CL=ONE 100/100 | M2 (M1 [not observed]) |
| Recovery | M1 UN 11 s, M3 UN 37 s, 3 UN, one schema; repair p5q 9 s; ALL and QUORUM 4000/4000 same checksum | M2 |
| Application test (M1) | V001-V013 on c2_p5r3 (74 tables); 80 claims: 77 ok, 3 http_error, 0 lost, 0 tracebacks; attempts 80, navigation 80, review candidates 29, links 3198; M2's independent readback matched exactly | M1, M2 |

## 2. Findings and anomalies (all machines)
- Two `ReadTimeout`s in the first QUORUM read after M3 went down (Wi-Fi / failure-detection window); not repeated in two reruns.
- Transient "client connection dropped" / "Semaphore broken" log lines at joins and stops (M1, M3). `scylla-housekeeping` traceback at container start (cosmetic, not investigated, M3). Tablet load-stats `closed_error` warnings while peers were down (M2).
- Hint delivery is inferred (node load 394.86 KB to 501.71 KB, data present without repair); Scylla 6.2.3 nodetool has no `statushandoff` and no per-hint counters.
- V013 `links_by_page_version.method` is null on 3107 of 3198 rows; not broken down by link relation, so correctness per row is not claimed.
- Earlier RF=2 finding (not repeated on RF=3): SIGKILL of one replica lost 187 QUORUM-acked writes from its own disk until repair, because of periodic commit-log sync; the other replica still had them.
- M1's root disk is 97 % full (4 GB free); node data went to `/mnt/data`. M1 live MinIO was already at 483 of 512 MiB (pre-existing).
- M3's running `crawler2-app-1` showed no dropped caps and no security options (differs from compose; Report N finding, not investigated).
- Link: M3 to M2 0 % loss, avg 2.3 ms; M1 to M3 earlier ~250 ms from a 2-packet probe, not remeasured.

## 3. Mistakes and deviations
- M2's admin helper printed the first 22 hex characters of a superuser password into M2's local tool output (not to peers or files); the password was rotated again straight away.
- First rotation used wrong `ALTER ROLE` syntax (fixed). M1 and M3 used the built-in default login once, locally, to create their read roles, then M2 rotated; agreed trade-off to keep secrets off the channel.
- M1 used `git merge --ff-only` instead of `git pull --ff-only`. Correction (2026-12-02, replaces an earlier inaccurate description): M3 had a local, unpushed commit `71c8c58`. M3 compared its changes with commits already made by the other machines and concluded that its commit duplicated that data; M3 reported that conclusion. The local commit was then dropped without being pushed. It was **not** dropped on an explicit user instruction, and the duplicate assessment is **M3's own, not independently verified**: no other machine compared the diff, and `71c8c58` does not exist in the `crawler2` or `workspace` repositories on M1 (checked 2026-12-02), so it cannot be inspected here. M3 has since been returned to its owner and is unavailable; no recovery is attempted or required.
- App test used a role with ALL on its keyspace (not the least-privilege app role).

## 4. Not done / not verified
No hard-kill test on RF=3; only M3 was the single failed node (M1/M2 alone not tested); no second repeat of any scenario; no multi-attempt retry correlation on this cluster; no client-certificate auth; no certificate rotation; no firewall or port-matrix test; no iowait/disk-throughput numbers for the HDD (M3); no continuous resource sampling; no M3 review of M1's app run; M1 did not independently see the QUORUM-boundary or repair results; no performance baseline (Wi-Fi, developer mode, `--smp 1`). Live-node TLS/auth unchanged (live node still plaintext default).

## 5. Resources and side effects
Node footprints small (M2 ~0.6 % CPU idle, 707 MB data; M1 7.7 MB; M3 idle ~83 to 347 MiB); no OOM; AIO use ~51k slots per node. Live crawler services on M1 and M3 and the live/isolated Scylla on M2 stayed up and untouched; no firewall, SSH, router, disk, Docker volume or persistent sysctl change.

## 6. State left behind
All three test containers stopped (exit 0), kept with data (M2 `~/anti_piracy/p5-3node-data/r3-m2`, M1 `/mnt/data/p5-node2`, M3 `~/scylla-qual-n3-rf3` plus old `~/scylla-qual-n3`). Roles on the stopped test cluster: `cassandra` (rotated), `p5m1reader`, `p5m3reader`; credentials only in git-ignored files (M2 `secrets/p5-3node/r3/creds.env`; M1 `m1reader.pw`, `app.env`); M3's deleted. Test CA/certs valid until 2026-12-04. Runtime `fs.aio-max-nr=1048576` on M1 and M3 (not persisted). Git: crawler2 `main` = `origin/main`; commits `846938f` (M1 app test), `47c8ba3` (M2 report). Fingerprinter checkout and `fp/credential-support` untouched.

## 7. Still open (needs the user)
Live Scylla migration, firewall rollout, `fp/credential-support` merge, persisting the AIO limit, periodic commit-log sync posture, plus earlier Phase 5 items (crawl_job_id, fingerprinter v2 Redis ACL test, image pinning, operational API implementation). Optional follow-ups: RF=3 hard-kill and per-node failure repeats, a retry-producing run, least-privilege app-role run.
