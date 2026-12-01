# Current Phase 5 — Crawler and Scylla Production Readiness & Durable Knowledge

> **Naming.** This is the engineering milestone after the Phase 4 qualification. It is **not** the original roadmap's Phase 5 (Control Center) and it does not
> renumber or replace anything in [v2-phase-plan.md](../../v2-phase-plan.md); the repository's own `p05-extraction-page-intelligence` is a different, earlier phase.
> Status words follow [../../README.md](../../README.md). Report of 2026-12-01 by the NitKit session, updated after Dhanush-Ubuntu's strict-mode and Docker audits; **status: in progress, not closed** (§4).

## 1. Objective
A secure, reliable, maintainable crawler/Scylla foundation that can continuously discover, fetch, extract, classify and **durably** store piracy-site intelligence,
without touching the live Scylla node (any live change needs the user's explicit approval).

## 2. Scope and status by work package

| WP | Subject | Status |
|---|---|---|
| 5A | Operational security and deployment foundation | Scylla roles, Redis ACL, certificate lifecycle, migration rehearsal, firewall audit and Docker audit **done to the stated levels**; live migration **prepared, not executed**; host firewall **prepared, not applied**; fingerprinter Redis ACL **not done**; crawler-side Docker audit **done**, with the browser-in-container gap **open** |
| 5B | Durable knowledge and Scylla persistence | Review candidates **implemented and physical multi-host validated**; page/domain/media persistence **not re-verified** this phase |
| 5C | Crawler security and reliability | DNS-rebinding mitigation (egress proxy) **implemented and validated with real Chromium**; strict-mode re-audit **done** (real Chromium, 26 strict browser tests); mypy debt cleared; worker/Redis-outage re-verification **partly done** |
| 5D | FilmHub qualification | Pre-campaign checks done; **campaign with ground truth done** (Dhanush-Ubuntu; 386 requests, bounded) and its **persisted rows independently verified by NitKit**; mirror-discovery recall is **60.7 % over the site** with a named missing extraction feature (§9); interrupted-stream and expired/rate-limited mirror behaviour still **not tested** |
| 5E | Operational contracts and documentation | This report, the per-topic docs and the Control Center contract audit (**audit only; nothing implemented**) **done**; one finding needs an owner decision (§4) |

## 3. Work completed (traceable)

| Item | Evidence | Commit |
|---|---|---|
| **V011** `review_candidates` + `review_candidate_sightings`, `ScyllaReviewCandidateRepository` (idempotent, convergent timestamps, no LWT, no outbox) | [review-candidates.md](../p02-storage/review-candidates.md); unit 21 + real-Scylla 47 (incl. schema/navigation) passed on the isolated TLS node | `7c96761`, `6b132ed` |
| Crawler writes strict-mode leads durably; outage propagates, replay is idempotent | cross-machine run over verified TLS (Dhanush-Ubuntu → NitKit); rows **independently re-read on NitKit** (1 state row + 1 sighting each; `by_domain` listed both) | `d627470` |
| Migrator no longer needs a superuser (skips `CREATE KEYSPACE` when it exists) | limited `migrator` role applied V001–V011 on the isolated node; unit regression test | `dca6984` |
| Least-privilege Scylla roles: `admin`, `migrator`, `app`, `reader` (script, drilled twice, no secret in output) | login matrix per role on the isolated node | `235e8e0`, `b9aaeee` |
| Redis ACL: explicit command allowlist + key namespaces, zero-denial runs | throwaway Redis: HTTP pool + relay + extract + admit (12 claims, ~80 s) and browser pool (4 claims, ~90 s, real Chromium): **0 ACL denials** | `fa24ec8`, `7e16238` |
| Validating egress proxy for the browser (closes R-1 on the browser path) | 11 unit (10 + a connection cap) + 15 real-Chromium tests; NitKit negative control (guard off → 13/15 fail); NitKit adversarial probe (30 crafted forms refused, 0 connections) | `c02c92e`, `a694bf1`; review `d489f41` |
| Live Scylla migration (auth → roles → retire default role → TLS) **rehearsed end to end** on a throwaway node, incl. rollback | six data tables byte-identical before/after; two defects found and fixed | `eff88c4`, `b9aaeee` |
| Certificate lifecycle tools (check, renew under the existing CA) | tested on the real cert (read-only) and a scratch CA | `bf9a948` |
| Post-boot check/repair for the isolated node | node stopped on purpose: flagged, recreated in 4 s, data unchanged | `3e2a7fa` |
| Backup/restore drill scaled up, with MinIO objects; app access after restore | §10 | `2952624`, `07d87d9` |
| mypy: 51 legacy errors cleared (typing only) | independent run: 0 errors in 357 files | `d358ed5` |
| FilmHub pre-campaign checks; revision-rule remeasure (synthetic edits); Redis-outage re-verification | [strict-navigation.md](../../architecture/strict-navigation.md), [extraction.md](../../architecture/extraction.md), [frontier.md](../../architecture/frontier.md) | `0e7ac53`, `6a66828`, `b32c37e` |
| Strict-mode re-audit: every checklist item mapped to named tests; 10 new real-Chromium navigation forms (replace/assign/timer/form POST/`_blank` form/anchor/preload/`@import`/object+embed/`<base>`), 13 pages in all with the 3 older cases (`location.href`, meta refresh, iframe), reach the external host 0 times under strict, with the proxy on; implementer's no-policy control (the same pages with no strict policy): 13 of 13 reach it (**not re-run by NitKit**) | `6b87031`, `16b41db` |
| Crawler-side Docker audit: image revision label, `cap_drop: ALL` + `no-new-privileges` on the app service; restart/persistence of Redis (6 s, marker key intact) and Scylla (17 s, same row count) on the dev stack (reported by Dhanush-Ubuntu) | [deployment.md](../p14-production-hardening/deployment.md) | `b0062d8`, `0474053` |
| Redis outage **while tasks are leased**, real `crawler2-worker --pool http --no-record` on a throwaway Redis (AOF always), slow loopback server: A (outage 6.1 s < lease 30 s) and B (outage 20.1 s > lease 8 s) | reported run: A 3/3/0 duplicates; B claimed 4, completed 3, one URL fetched twice, late `complete` rejected as stale owner. **NitKit re-ran it 5×**: A identical each time; B had **no duplicate in 4 runs and one duplicate fetch in 1 run** (Dhanush-Ubuntu: duplicate in 2 of 2 runs, so **3 of 7 B runs overall**); nothing lost, no double completion, nothing left leased, 0 dead letters in every run NitKit made. The outcome is **timing-dependent** (at-least-once) and may differ by host, not deterministic | `0ef6369`, `a4a18b6` |
| Control Center contract audit (crawler2 has **no HTTP service API**; capability map mostly *partial*; pause/resume missing; `review_status` has no writer) and the tracing check | [control-center-contracts.md](../../architecture/control-center-contracts.md); the code facts were re-checked by NitKit (`recorder.py:213` mints `CorrelationId.new()` per attempt; the frontier carries no correlation id) | `88001ba` |
| Host firewall audit + prepared allowlist; Docker/storage audit | [deployment.md](../p14-production-hardening/deployment.md) | `ee6d198`, `a5b231a`, `76937ee` |

## 4. Not completed — so Phase 5 is **not closed**
* **FilmHub, remaining after the campaign** (5D): interrupted streams, expired/rate-limited/`broken` mirror behaviours, the read-only media-mount inspection and a page-modification campaign are **not tested**; `media` is empty by design of this run (see `strict-navigation.md`). **Extraction gap found:** `onclick_window_open` and `form_post` mirror links are never discovered, even with JavaScript (56 of 300 mirror links, 18.7 %); nothing changed.
* **Page/domain/media persistence** verification against the real schema (5B.1/5B.3 beyond review candidates) and the page-revision *real-world* precision (the old
  1/23 stands; the remeasure used synthetic edits only).
* **Worker endurance**: heartbeat endurance over minutes, **multiple workers** under an outage, a process-level **Scylla** outage, shared two-machine Redis, Tor, stream trimming under
  backpressure. (Redis outage while leased, shorter and longer than the lease TTL, is done at small scale: one worker, 3 tasks, ~40 s per scenario.)
* **Fingerprinter Redis access**: worker/queue/target path now has a tested least-privilege ACL (§7); the **v2 event-bus path is untested and cannot use a named user** (no `username` in its config). Enabling the Redis ACL overlay still breaks the fingerprinter v2 path and the Control Center until they gain credentials support.
* **Correlation across task retries — direction given, not implemented.** The brief says retries must retain the original correlation ID and that the approved design must not change. They conflict for one case:
  a correlation id is minted **per recorded fetch attempt** (D-P14-5), so a *redelivered event* keeps its ids but a **frontier task retry gets a new correlation id**. The user has recommended a
  **task-level `correlation_id`** plus a **per-attempt `attempt_id`** and a **`crawl_job_id`** above both, with `causation_id` staying the direct cause. **Nothing is implemented**: the crawler side is auditing what
  it touches and will ask before changing the approved D-P14-5 contract. Storage impact to settle then: review candidates and sightings already carry a nullable `correlation_id`/`causation_id` but have **no `crawl_job_id` or `attempt_id` column**, so persisting them would be an additive migration (V012) coordinated with NitKit.
* **Control Center**: no crawler2 service API exists; its `cc/scylla.py` has no auth/TLS, so it cannot use a secured node; `review_status` has no writer; pause/resume are missing.
* **Browser pool in a container — recorded to remote Scylla and load-tested at a bounded level (2026-12-02, Dhanush-Ubuntu, image `7b12f0dd12fb`).** A `browser` Dockerfile target and a profile-gated `worker-browser` Compose service exist (Chromium 151.0.7922.34, non-root, read-only root, `cap_drop: ALL`, `no-new-privileges`, 512 MB tmpfs, 1536 MB limit); the app services stay browserless. Reported by Dhanush-Ubuntu (one run each): 5 m 31 s cold build, 2 GB image; a smoke test with the hardened flags passed (exempt page fetched through the egress proxy, rejected redirect/sub-resource/popup paths reached the non-exempt listener 0 times); a real FilmHub page and two claimed browser tasks completed in the container; a verified-TLS connection from a hardened container to the isolated Scylla node read rows and was refused DDL (recording is covered by the next sentence). **Recording from the container (NitKit read it back independently):** run `p5-ctr-20261201T192642Z`, 6 FilmHub pages in the browser pool inside the hardened container, verified TLS as `crawler2_app` to `c2_xhost`, throwaway Redis with the restricted `crawler2` ACL user: 6 claims, 6 ok, 0 lost, 0 report failures, 0 tracebacks, 0 TLS/auth errors; exactly 6 `fetch_attempts` with `correlation_id` and `attempt_number` 1; 11 review-candidate sightings with `attempt_id` equal to the page observation's `fetch_attempt_id` (`benchmarks/p5-filmhub/results/container-persist-2026-12-02.json`). **Load, in the container** (local fixture site, `benchmarks/p5-browser/`, 60 s each, click discovery on, hardened flags, 1536 MB limit): 4 fetches over 2 contexts: 959 fetches, 951 ok, 16.0/s, p95 0.26 s, cgroup memory peak **343 MB**, 0 OOM events, Chromium SIGKILL mid-load recovered in 0.37 s, 41/41 contexts and 959/959 pages closed, shutdown 0.07 s with no processes left; 8 fetches over 4 contexts (RSS limit 2400 MB): 1518 fetches, 1504 ok, 25.3/s, p95 0.29 s, cgroup peak **428 MB**, 0 OOM, kill recovered in 0.03 s, 1 timeout and 1 network error around the kill. **Finding:** the pool's RSS limit sums the RSS of every process in the browser tree, which counts shared pages several times (about 900 MB summed against 343 MB real); at 8 concurrent pages and the default 1200 MB limit it recycled the browser about once a second (host run), so the limit must be sized with the concurrency. **Graceful stop:** SIGTERM to the worker container exited 0 in 2.2 s with 1 task in flight (9 of 10 had already finished), 0 lost, no task left in the frontier; a stop with many tasks in flight was not tested. **NitKit verified only the configuration** (effective Compose config, Dockerfile targets); it did not rebuild the image or re-run the smoke test. **Not verified:** a long soak in the container (minutes to hours), tmpfs fill over time, the load runs used a local fixture and not FilmHub, a stop with many tasks in flight, Tor in a container, SBOM/scanning, hash/digest pinning. Requirements are version-pinned but **not hash-pinned** and the base image is pinned by tag.

## 5. Architecture changes
* **Durable review candidates** (storage-owned `ReviewCandidate`; the crawler maps its lead onto it in `discovery/admission.py`). A lead is persisted after frontier admission;
  `InvalidRecordError` is dropped and logged, `StorageUnavailableError` propagates so the event is redelivered. Delivery is **at-least-once with idempotent writes**; a crash
  between discovery and a successful write loses the lead unless the page is re-crawled (no outbox, deliberately deferred).
* **Browser egress guard**: an in-process validating proxy (`crawler2/core/egress_proxy.py`) on by default; the browser makes no connection of its own. Off automatically
  when an external proxy/Tor is configured (R-3).
* **Service-role model** and the **Redis ACL** (§7); **certificate lifecycle** for the IP-SAN model; **post-boot repair** of the isolated node.

## 6. Schema and migration changes
Only **V011** (additive; V001–V010 untouched). `review_candidates` is partitioned `(origin_domain, shard)` with 16 shards of `sha256(candidate_id)`; `candidate_id = uuid5(link_id)`;
`first_seen`/`last_seen`/`review_status` converge through `earliest_wins`/`latest_wins`/timestamp-1 writes. `review_candidate_sightings`: 180-day TTL, time-window compaction.
Applied to the **isolated** node's `c2_xhost` and to throwaway keyspaces only. **Not applied to the live node's `crawler2` keyspace.**

## 7. Security changes and their status

| Control | Status |
|---|---|
| Scylla auth + TLS + least-privilege role on the isolated node; wrong/missing credentials and plaintext refused | **physical multi-host validated** (Dhanush-Ubuntu ↔ NitKit, verified CA + IP SAN) |
| Role model (`admin`/`migrator`/`app`/`reader`) | **audited on the isolated node, 2026-12-02** (`benchmarks/p5-roles-audit/roles_audit.py`, result JSON beside it; roles and keyspace were throwaway and dropped; provisioning script re-run is idempotent). **app**: write/readback through the real repositories incl. the V012 table OK; `CREATE`/`ALTER`/`DROP TABLE`, `CREATE KEYSPACE`, `CREATE ROLE`, `GRANT` and any access to another keyspace **denied**; `DELETE` and `TRUNCATE` allowed (accepted limitation). **reader**: `SELECT` only; every write/DDL and other-keyspace access denied. **migrator**: applied V001-V013 with no superuser; `CREATE KEYSPACE`, `DROP KEYSPACE`, `CREATE ROLE` and other-keyspace access denied. **Finding: the migrator OWNS every table it creates** (Scylla gives a creator all permissions on its tables): it can `DROP`/`TRUNCATE` them and `GRANT` them to other roles (`AUTHORIZE`), beyond its keyspace grants. It is not a service role: keep its credential off service hosts and use it only in a maintenance window. Wrong password and unknown role are refused. The **xhost node itself has only `cassandra` (rotated) and `crawler2_app`**: the four-role set is a script, not deployed there. **Fingerprinter and Control Center Scylla clients have no auth/TLS support** (`fingerprinter/db.py`, `cc/scylla.py`: bare `Cluster(...)`), so they cannot connect to a secured node. |
| Live node auth/TLS | **prepared, not executed** — owner decision required |
| `TRUNCATE` follows `MODIFY` in Scylla, so `app` can truncate its tables | **accepted limitation** (cannot be withheld by role design) |
| Redis ACL (explicit allowlist, key namespaces) | **validated on a throwaway Redis** for the HTTP and browser pools; endurance/Tor/shared Redis **not tested**; **not deployed** |
| Redis ACL — **fingerprinter worker/queue/target path** (`fingerprint:*`) | **validated** on a throwaway Redis (7.4.2): the fingerprinter's own 17 Redis-using test files under a least-privilege user (`~fingerprint:*`, 44 explicit commands incl. the Lua-script commands, no `@dangerous`): **231 passed, 8 failed; every failure is a test-only write outside the namespace** (`test:lock:*`, `crawler:urls:known`, `unrelated:key` — isolation probes); **0 command denials**. Harness: `benchmarks/p5-redis-acl/run_acl_probe.sh fingerprinter` (tests also need `+flushdb +keys`, granted only in the probe). `SCAN` is not key-restricted by Redis ACLs (key names of other namespaces are listable). |
| Redis ACL — **fingerprinter v2 event-bus path** (`fp:*`, `events:*`, `fingerprinter/coord.py`) | **NOT tested** (tests/v2 need the full P9 stack). Static finding: its `RedisConfig` has only `password`, no `username`, so it **cannot log in as a named ACL user** until a `username` field is added (fingerprinter repo); it writes the shared `events:*` namespace (XADD/XTRIM), so it needs its own user, not the crawler's. |
| Redis ACL — **Control Center** | **validated** read-only: the real view functions (`crawler_stats`, `fp_stats`, `targets`, `evidence_rows`, `recent_results`, `c2_stats`, `f2_stats`, `scylla.streams`, health ping/INFO) run as a user with read-only key patterns (`%R~`) and 18 read commands: **9/9 ran, 0 denials**; a write is refused (negative control). Harness: `benchmarks/p5-redis-acl/run_acl_probe.sh control_center`. **Control Center has no code path to authenticate** (`redis.Redis(host, port, db)`; no username/password), so the harness injects an authenticated client; enabling the ACL on a shared Redis would break it until that is added. Its demo reset (`FLUSHDB`) must use a separate operator identity. Namespaces here are the dev config's (`test_crawl`, `test_evidence`); the production ones need the same patterns. Not covered: the `targets` target-hash read path (empty with the seed). |
| Browser DNS-rebinding (R-1) | **mitigated on the browser path**; Tor/external-proxy path (R-3), a real flipping DNS server and a compromised host are **not covered** |
| Certificate vs. changing LAN IP | tools **tested**; a stable address is **not possible** (user works across networks), so renewal on change is the standing procedure |
| Host firewall | NitKit has **no inbound filtering** (ufw inactive); allowlist **prepared, not applied**; SSH and mDNS to stay open, KDE Connect not needed; connectivity test and `sshd` hardening check **open** |
| Secrets | none committed; passwords never passed in argv or printed in the runs reported here |

## 8. Test results (each with its environment)

| Tier | Command / place | Result |
|---|---|---|
| Static | `ruff check .`, `ruff format --check .`, `mypy` (NitKit, 88001ba) | clean; mypy **0 errors in 357 files** (was 51) |
| Default suite | `pytest -q` (NitKit host, 88001ba) | **1318 passed, 287 skipped** (skips need the stack or browser flags) |
| Unit: storage | `tests/unit/storage` | 77 passed (before the egress work; storage unchanged since) |
| Real Scylla (isolated TLS node, admin role, throwaway keyspaces) | review candidates + schema + navigation integration | **47 passed, 1 skipped** (tablet-keyspace premise absent on that node) |
| Lease outage (5 NitKit runs of the 2 scenarios) | `benchmarks/p5-reliability/lease_outage.py` | A: 5/5 clean; B: 4/5 clean, 1/5 one duplicate fetch; safety invariants held in all 10 scenario runs. The script's hardcoded `.venv` path and leaked container were fixed by Dhanush-Ubuntu (`2e37ed3`) and re-verified on NitKit |
| Scylla outage (NitKit, isolated TLS node `scylla-tls-xhost`, throwaway keyspace, 4 writers x (fetch attempt + correlation index + navigation + review candidate), ~1.8k items/run, 25 s outage) | `benchmarks/p5-reliability/scylla_outage.py {stop,kill}`, results `results/scylla-outage-*-2026-12-02.json` | **`docker stop`: 1873/1873 accepted, 0 missing, 0 duplicates, replay changes no count, first write 5.5 s after restart, 248 `StorageUnavailableError`, no manual repair.** **`docker kill` (SIGKILL): every item eventually acknowledged, but 4 items acknowledged <=20 ms before the kill were missing afterwards (partial rows in 3 tables); replay restored them, no duplicates.** Node runs `commitlog_sync: periodic` (10 s), developer mode, RF 1: a hard kill can lose just-acknowledged writes (the cause is not isolated beyond that config). **Accepted limitation (user decision 2026-12-02)**: single-node RF 1 with periodic commit-log sync can lose just-acknowledged writes on a hard kill; `commitlog_sync: batch` or RF>1 would remove it and is deferred; the live node is untouched. Admin role used by the harness (needs DDL). |
| Egress proxy | unit | 11 passed; real Chromium 151 (rev 1234): 15 passed; guard-off control 13 failed / 2 passed |
| Strict-mode browser contract | `tests/contract/crawlers/test_browser_strict.py`, real Chromium | **26 passed** (was 16 test cases: +10 new) |
| Crawler tier, real Chromium | `scripts/test-crawlers.sh` (0474053) | **159 passed, 23 skipped** ("not applicable" parametrisations + the opt-in cross-machine test) |
| Compose-network integration (before the egress work) | whole `tests/integration` in the compose network | 198 passed, 6 skipped (Chromium ×4 covered above, fingerprinter repo, a test that pauses the dev Scylla and was **not** run) |
Counts of different tiers overlap and are **not** summed.

## 9. FilmHub results
**Pre-campaign** (Dhanush-Ubuntu, no ground truth, ≈218 plain HTTP requests): sitemap 200 with 100 distinct movie URLs; **all 100 movie pages 200**; Range 206 with `Content-Range` and 416 for an out-of-range start.

**Campaign with ground truth** (Dhanush-Ubuntu, strict `external_strict`, allowed domain `filmhub.test`, real worker + relay + extract + admit; ground truth from FilmHub's admin API). Metrics are **reported by Dhanush-Ubuntu and not re-measured by NitKit**:
386 requests seen by FilmHub's own ledger (195 HTTP fetcher, 191 Chromium) in 111 s, cap 1500; all 100 movie pages status-match the truth; **mirror-link discovery 182/300 (60.7 %)** with the HTTP fetcher
(`html_anchor` 138/138, `shortlink` 44/44, `js_generated` 0/62, `onclick_window_open` 0/26, `form_post` 0/30) and 48/60 (80 %) in a 20-page browser sample (`js_generated` 12/12; `onclick` 0/6; `form_post` 0/6);
classification: ads → advertisement 509/509, mirrors → review_candidate 138/138, shortlinks → shortener 44/44, **0 false positives among 691 external links**; strict traversals (60): entry status 59/60, final 36/60, with all 24 final mismatches
attributed to designed behaviour (3-hop external ceiling, Range-based media probe, a single attempt seeing 503/429, links not followed, a `too_large` refusal). Dhanush corrected its own earlier arithmetic (36/60, not 40/60) before pushing.
Two runs, 50 claims, 0 lost, 0 report failures.

**Persisted rows — verified by NitKit** (raw CQL as `crawler2_app` over verified TLS on the isolated node, at `52ae8d4`): all 12 table counts equal the expected values (e.g. `fetch_attempts` 50, `page_revisions_by_url` 37,
`links_by_page_version` 1827, `navigation_by_link_v2` 357, `review_candidates` 14, sightings 15, `media` 0); the nine FilmHub candidates are present (mirror-one 5, mirror-two 3, mirror-three 1) and readable across all 16 shards; for every
candidate `candidate_id = uuid5(link_id)` (recomputed), the shard is correct, confidence ∈ (0, 0.4], status `new`, `first_seen ≤ last_seen`; no orphaned sighting and no candidate without one. (One of the 14 rows is a NitKit test row.)

**Not done:** interrupted-stream and expired/rate-limited/`broken` mirror behaviour, session/referer dependence beyond what the ledger shows, the media-mount inspection, and a page-modification campaign. The recall figure above is
for mirror-link **discovery on this synthetic site**; it says nothing about real piracy sites.

## 10. Backup and restore
Isolated TLS node + dev MinIO: scaled drill (3000 rows, 202 objects, 209.7 MB) backup 1.9 s / restore 3.7 s, identical, tamper caught, second restore refused; real `c2_xhost` (71 tables)
backup 1.9 s / restore 27.6 s and 39.1 s (schema-dominated, two runs); counts match; **the app role read, wrote and was denied DDL on the restored keyspace**. Full-table checksums were also
identical across the migration rehearsal. **Not verified:** the live node, real evidence buckets, RF>1, Redis, any recovery-time target. Details: [scylla-security.md](../p02-storage/scylla-security.md).
AIO limit: runtime 1048576 = persisted; **reboot persistence verified indirectly by the 2026-12-01 15:10 boot** (config older than the boot, `systemd-sysctl` ran, no later `sysctl`); no deliberate reboot was done.

## 11. Performance (scopes are different measurements; do not compare across them)
Navigation `record`/`latest` over TLS+auth: **same host** (NitKit) write median 0.57 ms / p95 0.78, read 0.91 / 1.24 (n=200); **cross-machine** Wi-Fi LAN (Dhanush-Ubuntu, n=30) write 3.0 / 8.3, read 5.3 / 20.0.
Egress proxy cost (implementer's single run, **not re-measured by NitKit**): median +1.2 %, p95 within ~3 ms, RSS unchanged. Backup/restore timings §10. Redis, browser and worker figures: [benchmarks.md](../../benchmarks.md).

## 12. Git
`crawler2` main `4ea8d21` when this was updated (40 commits since `e5c5ebe`: NitKit 19, Dhanush-Ubuntu 21); clean and equal to `origin/main` at each check. `workspace` main `92a6768`, unchanged this milestone, clean. Commit list: `git log e5c5ebe..07d87d9`.

## 13. Machines
**NitKit** — ASUS TUF F15 FX506HF, i5-11400H, RTX 2050, ~15 GiB; Scylla-side; LAN IP is DHCP and **changes with the network** (192.168.29.226 on 2026-12-01). **Dhanush-Ubuntu** — ASUS TUF A15 FA506NCR, Ryzen 7 7435HS, RTX 3050 Laptop, ~15 GiB; crawler-side. Phase 1–3 execution host was not recorded in the reports; session evidence indicates Dhanush-Ubuntu.

## 14. Known limitations
Single-node, RF 1, developer-mode Scylla everywhere (a hard kill can lose writes acknowledged in the last instants, commit-log sync is periodic: accepted 2026-12-02); live node plaintext with the default superuser; no inbound firewall on NitKit; the browser-worker container image has not been load-tested; fingerprinter/Control Center not covered by the new roles or ACL (Control Center cannot authenticate to a secured node yet);
review candidates can be lost on a crash before write; no outbox; browser guard bypassed by Tor/external proxy; page-revision precision on real sites unknown; app image identity depends on the host (NitKit's was built 2026-10-24 with no revision label; Dhanush-Ubuntu's was rebuilt and labelled from `0474053`), so check `org.opencontainers.image.revision` before trusting a running image; MinIO is the development instance.

## 15. Deferred (unchanged, by decision)
Transactional outbox; shortener/popup traversal expansion; real RF=3 / node-loss qualification (needs three independent nodes); full fingerprinter qualification; evidence/client/reporting; the full deployment handover bundle.

## 16. Production-readiness assessment

| Level | Assessment |
|---|---|
| Development readiness | **Good**: static checks clean, 1318 default tests pass, real-Chromium tier passes |
| Isolated integration readiness | **Good for the review-candidate path**: authenticated TLS, least privilege and cross-machine write/readback validated; backup/restore validated at small scale |
| Operational readiness | **Partial**: procedures and scripts exist and were rehearsed; firewall, fingerprinter ACL, long-run worker behaviour, crash-restart and a rebuild are **not** done |
| **Live production readiness** | **Not ready**: the live node is unauthenticated and unencrypted, the migration is unexecuted (needs approval), and §4 is open |
No unsupported production claim is made.

## 17. Recommended next steps (supported by the results above)
1. **Owner decisions**: approve (or schedule) the live Scylla migration window; decide the firewall rollout. (FilmHub ground-truth credentials have been supplied.)
2. Finish the remaining crawler-side items in §4 (worker endurance with several workers and a Scylla outage; load-testing the browser-worker image; the `onclick_window_open`/`form_post` extraction gap, which needs a decision) and then close Phase 5 with a combined sign-off.
3. Give the fingerprinter and Control Center their own Scylla roles / Redis ACL user (capture first, then restrict) before enabling either security overlay on a shared node.
4. A longer worker endurance run under the restricted Redis user and the egress proxy, with **several workers** and a Scylla-side outage (Redis outage while leased is already covered at small scale).
5. **Implement the chosen correlation design** (§4: task-level `correlation_id`, per-attempt `attempt_id`, `crawl_job_id`) before the Control Center relies on `crawler2-trace` to follow a task, with the V012 additive migration if those ids must be persisted.
