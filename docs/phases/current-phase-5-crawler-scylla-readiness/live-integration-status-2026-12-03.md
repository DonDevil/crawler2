# Phase 5 live integration status — 2026-12-03 (M1 Dhanush-Ubuntu + M2 NitKit)

Result: **PARTIALLY PASSED.** The crawler-to-live-Scylla path works end to end for fetch, job association, extraction, V015, V016, MinIO and the Operational API.
One stage is **not** proven: crawler-output → Fingerprinter. The browser queue path is proven only with a local fixture, not a real FilmHub page. Phase 5 is not closed.
Single Scylla node, RF=1: this is **not** high availability and nothing here claims production resilience.

Everything below marked LIVE ran against NitKit's live Scylla (`192.168.29.226:19042`, TLS verified with `secrets/tls/ca.pem`, role `crawler2_app`) and M1's real Redis (ACL on, user `crawler2`) and M1's MinIO (user `crawler2-svc`). Dev-node evidence is labelled DEV. The `dev_rehearsal_*.sh` scripts are DEV scripts and are unchanged.

## A. Completed and verified (evidence)

| Item | Evidence |
|---|---|
| Git integration | crawler `main` = `60c11af` (includes `a59edde`), clean, == origin on M1 and M2 (M2 fast-forwarded `a78a07c`→`60c11af`). Fingerprinter `origin/main` = `f41c9d3`. `p5/outage-live-script` left unmerged. |
| Redis ACL (LIVE) | unauthenticated → `NOAUTH`; `default` user off; `fingerprinter` identity: own `fp:*` keys allowed, `FLUSHALL`, `CONFIG`, `ACL`, `PING`, crawler keys all `NOPERM`. |
| Qdrant | 401 without key, 200 with the container's active key (key not printed, not rotated). |
| Scylla TLS/auth (LIVE) | M1 handshake TLSv1.3, certificate verified against the CA; M2: unauthenticated rejected, `cassandra` login rejected, plain non-TLS refused, `crawler2_app` over TLS OK. |
| Schema/migrations (LIVE) | `schema_migrations` versions 1–16, V015 (12-02 13:23Z) and V016 (14:05Z) recorded, SHA-256 of all 16 == repo; neither re-run. Single node (`system.peers` empty). |
| App role (LIVE) | grants = SELECT + MODIFY on `crawler2` only (grant list; no live DDL probes were run, see B). |
| `redirect_limit` | `_COARSE` → `stopped` (`navigation.py:313`); column is plain text; no consumer inspected by M2 rejects it; its coverage test passes. |
| V015 job→URL (LIVE) | jobs `job_01a23cdf…`(A) / `job_01a23ce0…`(B) (run 1707) and `job_01a23ce45…`/`job_01a23ce48…`/`job_01a23ce4d…`/`job_01a23ce505…` (run 1712): `movie-026` associated with A (17:07:18.611Z) **and** B (`joined`, shared_with_job=A, later timestamp); A's original timestamp unchanged; T2 joins T1. `crawl_job_urls.state=succeeded`. M2 read back directly. |
| Fetch persistence (LIVE) | after MinIO fix: new 200 `response` attempts + `latest_observation` for `movie-026`/`movie-011`; outbox +5 `fetch.completed` +5 `page.observed` (run 1712); `attempts_by_crawl_job` 1 per leader job. |
| V016 (LIVE, run 1736) | URL `http://localhost:18097/p5live-20261203-1736.html`, jobs `job_01a23cfac8877b8991139ec372637810` (ONE) and `job_01a23cfb855a7648a851f5e2242cb952` (TWO): exactly 1 `page_metadata_changes` row (title, `Live Title ONE`→`Live Title TWO`, `p5-extract/v1`, `html-normalized/v1`), `page_metadata_current` previous_value=ONE, **1** `page_revisions_by_url` revision (same normalized digest `sha256:2932e47f…` on both page versions), 1 link per version. Baseline + 12-12 FilmHub pages: 1 revision each, 0 metadata changes. |
| MinIO unique object (LIVE) | wrote `raw/sha256/bc/96/bc963ff14e4fd9c02fea6fbf1aa9bf0bf78d3b07ac1f81df7c8ca964960d4f69` (46 B) as `crawler2-svc`, re-read, sha256 == key, still present. |
| MinIO write/read/checksum (LIVE) | `crawler2-raw` objects `raw/sha256/db/99/db995101…7e49` (ONE) and `raw/sha256/5d/d1/5dd1a9a4…69c5` (TWO), 180 bytes each, re-read as `crawler2-svc` and re-hashed == key; Scylla observations/`latest_observation_by_url` point to those keys (M2). Objects still present. |
| Browser click via queue (LIVE, FIXTURE) | local page `http://localhost:18099/p5click-20261203-1808.html`, job `job_01a23d17bbfa71cf9cb448e4e43f8e53`: Scylla shows `fetch_attempts_by_url` capability `http` 200 (18:08:22) then `browser` 200 (18:08:30) (the `needs_js` outcome is only in worker log/Redis, not stored); browser page version `7721a952…` has exactly 1 link, `onclick`, to `http://filmhub.test/movie/movie-051`, a URL built at click time and absent from the page source; `movie-051` then admitted (dedicated group `p5live-admit`) and fetched 200 (18:10:03); `crawl_job_urls` both `succeeded`; M2 read it back. Fixture, not a real FilmHub page. |
| Retry behaviour (LIVE, run 1707) | all 5 claims fetched 200 but MinIO returned 403 → `defer` (`storage_unavailable`): **0 acked as success, 0 attempts, 0 outbox rows, 0 lost**, tasks re-queued and completed on re-run. |
| Operational API (LIVE data) | loopback, roles `crawler2_reader` + Redis `ops`, bearer tokens: `/v1/health` 200; `/v1/ready` no token 401, bad token 401, read token 200; `/v1/jobs/<id>` 200 with the real job rows; `POST /v1/pause` with a read-only token 403; responses contain no Redis/credential strings. Temporary server stopped, token files shredded. |
| Relay/extract worker path (LIVE) | one relay cycle published 222 events; extraction processed this run's 5+ events with 0 tracebacks; second relay: `outbox` 0 unpublished, 32 checkpoints advanced (M2). |
| Earlier results still standing | 1,280 unit, 139 browser/fetcher (22 skipped), 43 click, 210 Fingerprinter ACL, 42 P10 integration, 262-object `crawler2-raw` hash check. Not rerun tonight. |

## B. Completed but partially verified

* **Browser click discovery**: queue path proven live with a **fixture** (see A). Not proven against a real FilmHub page through the queue: the FilmHub evidence is the fetcher-path harness (`click_modes.py --pages 2`: unique targets off 62 → on/auto 63, 1 `destination_found`, JSON output only, nothing persisted) and the earlier preliminary 20-page evaluation (mirror recall already 100 % with clicks off).
* **Fingerprinter**: credentials/ACL verified (above); **no crawler-discovered media item was processed**. FilmHub pages yield no media on this path (`media_by_page_version` = 0 for the 1712 page versions, read by M2), the only `media.discovered` / `encode.requested` events in M1's Redis are old `gui-prod` ones whose bodies are not in M1's MinIO, and the only fixture run was FIXTURE-BASED, not crawler output and not live Scylla: `tests/p10/test_flow.py::test_both_directions_held_and_no_reencode` (synthetic media, `origin/main` `f41c9d3` extracted read-only to scratch, real Qdrant with the active key, M1 dev Scylla throwaway keyspace, throwaway Redis/MinIO names) passed, 1 test, 25 s, as the Redis `operator` identity (the test prefixes are outside the `fingerprinter` ACL scope). Results live in that throwaway dev keyspace, not in live Scylla, so M2 cannot read them there; the Operational API has no Fingerprinter result route (earlier 42 P10 tests used the `operator` Redis identity against dev stack + real Qdrant).
* **App role least privilege**: shown by grants and by successful app reads/writes; DDL-denial and cross-keyspace probes were not run live (M2's attempt was blocked by the harness as too destructive); the earlier bounded test (`c68b787`) covers them.
* **MinIO**: integrity proven for the 262 `crawler2-raw` objects before tonight and for the 2 test objects; **not** for the other ~1,190 buckets (Fingerprinter/integration-test buckets).
* **Operational API**: only job readback was exercised. `/v1/trace/*`, `/v1/frontier`, review-candidate routes were not re-run against the live job.

## C. Outstanding Phase 5 work

1. Crawler output → Fingerprinter (media registry chain `media.discovered` → probe → hash → encode → Fingerprinter) with a processing result readable via the API. Needs a FilmHub target that produces media, or a labelled fixture.
2. Browser queue path against a real FilmHub page that needs rendering and has a click-revealed destination (fixture proven only).
3. `crawl_job_urls.fetch_attempt_id` is NULL on every live row. State advances to `succeeded` but the attempt link is never set. Not yet determined whether by design (M2 to check the code); if not, the API/Dashboard cannot link job-URL → attempt from that column (use `attempts_by_crawl_job`).
4. Deployment: the running `crawler2-app-1` is the old image `localhost/crawler2-app:dev` (`sha256:64eb08570587…`, revision `0474053`, pre-redirect/click/V015/V016). It only runs `crawler2-check … && sleep infinity`; the live tests ran from the host (`env/bin/*` at `60c11af`). A newer image `localhost/crawler2-app:rev-a59edde` (`sha256:96eefea084bb…`, revision label `a59edde`) exists. No registry digest exists or is claimed. Recreating the container needs an explicit decision.
5. `crawler2-svc` least-privilege MinIO user was **provisioned tonight on M1** (see D/changes); the Compose/secure provisioning is not yet part of any repeatable M1 setup step.

## D. Deferred by explicit decision (not unfinished mandatory work)

Scylla outage/re-claim test (branch `p5/outage-live-script`, unmerged); hard-kill recovery; new backups for Redis/MinIO/Qdrant; `/v1/workers` and `/v1/failures/stats` (no data source, return 404); firewall deployment; multi-node RF=3 (procedure in `rf3-migration.md`); broad failure matrix; deletion of retained buckets/rollback material/copied secrets.

## E. Deployment limitations (do not conceal)

* Scylla: **one node, RF=1** (`datacenter1:1` for crawler2/fingerprinter/system_auth). Not HA. No three-node claim.
* The live outbox contained **212 unpublished events from 2026-11-21…12-02 (gui-prod/test)**. Option A (chosen by the owner) relayed them: published_at now set, 32 relay checkpoints moved from bucket 29921300 → 29938648 (M2 holds a snapshot of the old checkpoints). M2 has only row counts from before, so it **cannot prove no other column of those 212 old rows changed**.
* ~91 of those old events reference raw objects that are **not** in M1's MinIO. The extractor logs `NoSuchKey` and stops a batch at the first such event (head-of-line blocking, entry left pending). They remain pending in the default `extraction` group on M1's Redis (3 old events were processed and acked there). This run used a separate consumer group `p5live-extract` (created at this run's first event; 58 old interleaved entries were acked in that group only). Anyone running `crawler2-extract` with the default group against this Redis will stall on them until they are acked or the raw objects exist.
* `localhost:18097` test pages and the Redis keys `sm-*`/`test-*` (leftover tasks from earlier tests) remain; nothing was cleaned.
* Scylla traffic crosses Wi-Fi (RTT 2–110 ms observed).
* Orphaned consumer groups on M1 Redis from tonight: `p5live-extract` (`page.observed`), `p5live-admit` (`urls.discovered`); the default `extraction` group still has 91 stalled old events.

## F. Handover for Dashboard / documentation

* Crawler `60c11af`; Fingerprinter `f41c9d3` (M1's local Fingerprinter checkout is the benchmark branch `fp-eval/real-film-dataset` and was not touched); schema version 16.
* Operational API (`python -m crawler2.ops_api.cli serve --tokens FILE --port N`; tokens via `… token --tokens FILE --name N --scope ops:read|ops:control|ops:admin`): `GET /v1/health` (no auth), `/v1/ready`, `/v1/jobs`, `/v1/jobs/{id}`, `/v1/trace/correlation/{id}`, `/v1/trace/attempt/{id}`, `/v1/review-candidates`, `/v1/frontier`, `/v1/frontier/dead-letters`, `/v1/config/strict` (`ops:read`); `POST /v1/pause|resume` (`ops:control`); `POST /v1/review-candidates/{id}/status`; `POST /v1/sandbox/reset` (`ops:admin`). Unavailable: `/v1/workers`, `/v1/failures/stats` (404). The server uses the Redis `ops` user (read-only) and a Scylla reader role; browsers must never get Redis access or credentials.
* Redis: ACL users `crawler2`, `ops`, `monitor`, `fingerprinter`, `operator`; `default` off. Dashboard must use the API only.
* Live objects: bucket `crawler2-raw`, key layout `raw/sha256/<h[0:2]>/<h[2:4]>/<sha256>`.
* Fingerprinter entry points: `worker/main.py`, `worker/fingerprint_worker.py`, `worker/matching_handler.py`; crawler side `crawler2-media` (`resolve|probe|hash|encode|representations`).
* Reproduce the short live smoke: `PHASE=fetch benchmarks/p5-live/live_e2e.sh` (fetch + V015 only), `PHASE=full …` adds relay/extract (**read E first**: use a dedicated consumer group via `CRAWLER2_EXTRACTION__CONSUMER_GROUP`, and tell the Scylla owner because relay checkpoints are shared). `ONLY_T=1` runs just the title-flip pair. The script prints the real `job_…` ids for readback.
* The Dashboard must not hide: single node/RF=1; Fingerprinter not driven by crawler output; browser queue path proven with a fixture only; `fetch_attempt_id` NULL; workers/failures endpoints absent; old outbox events relayed on 2026-12-03.

## Changes made tonight

* New files: this document, `benchmarks/p5-live/live_e2e.sh`; `benchmarks/p5-live/click_live.sh`.
* Config/deployment on M1: MinIO policy `crawler2-app` + user `crawler2-svc` created on `crawler2-minio-1` via `deploy/secure/provision-minio.sh` (bucket `crawler2-raw` already existed; no deletions); a consumer group `p5live-extract` on M1 Redis. No containers recreated; no secrets rotated or printed; no schema change; V015/V016 not re-run.
* M2: relay checkpoints snapshot kept in `~/anti_piracy/backups/p5live/`; no writes.

## Tests executed tonight

M1↔M2 TCP/TLS probe; Redis ACL probes; Qdrant 401/200; live fetch smoke (runs 1707, 1712, 1736); relay/extract against live; MinIO re-read+hash of 2 objects; Operational API auth/job/scope probes; 2-page click harness. Not run: unit/browser/click suites, 210-test ACL suite, benchmarks, outage/hard-kill, backups.
