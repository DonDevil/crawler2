# M1 (Dhanush-Ubuntu) — Phase 5 crawler side, 2026-12-03 evidence and demo runbook

Written by M1 for the canonical report (maintained by M2). No secret values appear here.

## 1. Git

| Item | Value |
|---|---|
| main before | local `cd5a091` (stale: 3 docs commits behind), remote `a78a07c` (NitKit's number is right; M1's was stale) |
| merged (non-ff) | `p5/redirect-hops` (26d5e78), `p5/click-discovery` (202bea3), `p5/ops-http-acl-probe` (b27d82b) |
| not merged | `p5/outage-live-script` (853ecf4): needs M2 to stop Scylla mid-run; already exercised once (21 ok / 19 deferred); optional rerun with preserved Redis state deferred |
| fixes added | `redirect_limit` had no coarse bucket in `storage/scylla/navigation.py::_COARSE` -> `KeyError` on persist; mapped to `stopped`, guard test `test_every_traversal_status_has_a_persisted_coarse_bucket` |
| Fingerprinter | `f41c9d3` (Scylla user/password, verified TLS, Redis ACL username) is on the fingerprinter repo's `origin/main` (not in crawler2) |

Tests on the merged tree: unit 1280 passed; browser/fetcher contract with Chromium 139 passed / 22 skipped; click classifier + Chromium 43 passed.

## 2. Redirect hops, downstream compatibility

`redirect_limit` is a new `TraversalStatus` (text column, no CQL enum). Only consumer with a closed mapping was `_COARSE` (fixed above). `stop_reason=redirect_limit_exceeded` is a free-text field. HTTP/Tor, strict mode, browser (main frame and sub-resources) and media hashing share `crawler2.core.redirects`. A policy refusal keeps its own reason; the ceiling only stops a destination the policy would allow and never charges the external budget. Global default fell from 10 to 3 on every path (no fetcher keeps its own count). Settings still allow `max_redirects` up to 30 per path. M2: please confirm no Scylla-side consumer enumerates `navigation.status`.

## 3. Click discovery (limits reviewed)

Per page: 8 s total budget (enumeration + clicks + waits), 1.5 s wait per click, max 10 clicks (`auto`) / 40 (`on`), 200 controls scanned. Budget is checked before every click (`time_budget` skip) and bounds each evaluate. Unsafe/POST/submit/hidden controls are skipped with a recorded reason. Existing fixes preserved (tests green).

FilmHub, 20 sampled movie pages, real Chromium, same pages per mode (`benchmarks/p5-filmhub/click_modes.py`, result `results/click-modes-2026-12-03.json`). **Preliminary: one run, 20 pages, FilmHub only.**

| | off | auto | on |
|---|---|---|---|
| unique link targets | 283 | 292 | 292 |
| links extracted (total) | 919 | 930 | 930 |
| extra unique targets vs off | 0 | 9 (6 mirror, 3 ad) | 9 (6 mirror, 3 ad) |
| controls seen / clicked / skipped | 0 / 0 / 0 | 52 / 6 / 46 | 52 / 6 / 46 |
| skip reasons | | hidden 20, submit_control 26 | same |
| click outcomes | | 6 destination_found | 6 destination_found |
| timeouts/errors, no-effect clicks | | 0, 0 | 0, 0 |
| avg time per click | | 0.70 s | 0.91 s |
| avg page time / wall for 20 pages | 1.63 s / 32.9 s | 1.34 s / 27.0 s | 1.50 s / 30.3 s |
| mirror recall by style (truth) | 100% all 5 styles | 100% | 100% |
| clicks reaching only ad/tracker hosts | | 0 | 0 |

Reading: on FilmHub the static + rendered DOM already finds every truth mirror link (recall 100% in `off`), so recall cannot improve. Clicks add 9 extra destinations (the redirect targets behind 6 controls: 6 mirror, 3 ad) for about 0.7 s each; wall-time differences between modes are within run noise (the `off` run was first, with browser warm-up). `on` = `auto` here because FilmHub has no uncertain-purpose controls. Not claimed: precision/recall beyond the link-style recall above, generalisation to real sites. Request counts from FilmHub's ledger are not valid for the browser (the ledger match uses the HTTP fetcher's user agent).

## 4. Redis ACL, live (2026-12-03 ~18:00 IST)

* Rollback: effective compose + container inspect + full copy of `secrets/` in `~/anti_piracy/.rollback-2026-12-03/` (0700; delete it after the demo, with the owner's yes). Redis held only the transient frontier (dbsize 0) and no crawl/backup/migration was running.
* Applied with `docker compose -f docker-compose.yml -f docker-compose.redis-acl.yml up -d` (`redis-acl-init` installs the 0600 ACL file and the monitor password into the data volume as uid redis; nothing 0600 is bind-mounted for an unprivileged uid; `default` user off).
* Rollback command: `docker compose up -d --force-recreate redis app` (plain compose file, no ACL).
* Identities: `crawler2` (app, workers, discovery), `monitor` (healthcheck, read-only), `ops` (operational API), `fingerprinter`, `operator` (admin, break-glass). Existing passwords unchanged; two new ones generated (`redis_fingerprinter_password`, `redis_ops_password`).
* Evidence: `benchmarks/p5-redis-acl/live_acl_check.py` against live Redis: **27/27** (anonymous and wrong password rejected; per-identity login; 11 negative controls across ops/app/fingerprinter denied; ops HTTP layer over live Redis: frontier, dead-letters, strict config, pause/resume with control token, 403 with read token, 401 without token; `/v1/workers` and `/v1/failures/stats` still 404; exactly the 4 expected `ops` denials in ACL LOG). App container healthy and `crawler2-check` ok for redis/scylla/minio. Throwaway rehearsal 23/23 earlier the same hour with the freshly rendered template.
* Host tools that used `127.0.0.1:16379` without credentials (integration tests) now need `CRAWLER2_REDIS__USERNAME/PASSWORD` (`secrets/app.redis.env`).
* The `benchmarks/p5-live/*.sh` scripts use a throwaway Redis and are unaffected.

## 5. Container hardening (live)

Redis and MinIO recreated with `docker compose up -d --no-deps` from the already-hardened compose (data volumes untouched):

| | before | after |
|---|---|---|
| Redis | root, rw root fs, all caps | user `redis`, read-only root, `cap_drop ALL`, `no-new-privileges`, tmpfs /tmp, `/data` volume (AOF on), digest-pinned `redis:7.4.2-alpine@sha256:02419de7…` |
| MinIO | same | read-only root, `cap_drop ALL`, `no-new-privileges`, tmpfs /tmp; stays root because the data tree is root-owned; digest-pinned `pgsty/minio:RELEASE.2026-08-04…@sha256:b6bfe723…` |

MinIO data check: 1042 bucket directories before and after; `crawler2-raw` lists 262 objects; API healthy. Total bytes fell 1,611,914,930 -> 1,565,759,025 (-46 MB), all inside `.minio.sys` (now 20.7 MB; MinIO metadata/cache housekeeping on restart); bucket data directories were not measured individually before the restart, so "no object lost" rests on the bucket count and the post-restart listing, not on a byte-for-byte comparison.

**Image pinning:** Redis, MinIO, Scylla and the Python base are digest-pinned in compose. `localhost/crawler2-app:dev` (`sha256:64eb0857…`) and `localhost/crawler2-browser:dev` (`sha256:831c96db…`) are locally built: the values are local image IDs, not registry digests, and cannot be pinned in compose without pushing to a registry. Not changed; agree with M2 how to record them (tag by git revision and note the ID in the runbook).

## 6. MinIO bucket deletion

**Not performed.** The audit in the canonical report (line "MinIO capacity") lists candidates (`fp-blast20261116-*`, `fp-offline20261117-*`, empty `crawler2-it-*`) and says their disposable status is *unproven*; none of those names exists in MinIO now and no exact bucket was identified. Current candidates by size: `crawler2-bench` 1.46 GB of the 1.57 GB total; `crawler2-raw` 6 MB; `crawler2-demo-raw` 52 KB. Owner must name the exact bucket (and confirm `benchmarks`/docs do not reference it) before anything is deleted.

## 7. Backup requirements (Redis, MinIO, Qdrant), assessment only

| Store | Size | Durable? | Loss consequence | Proposed RPO / RTO | Simplest method | Where / verify |
|---|---|---|---|---|---|---|
| Redis (frontier, streams, pause flag) | 37 MB | Transient by design; Scylla holds durable knowledge | queued URLs and unacked events lost; crawl restarts from seeds/jobs; fingerprinter queue lost | RPO hours, RTO minutes; AOF on local volume already covers restart | none new; nightly `BGSAVE` copy optional | restore into throwaway Redis, `dbsize` |
| MinIO (raw pages, fingerprints) | 1.3 GB (1.46 GB is `crawler2-bench`) | `crawler2-raw` and fingerprinter buckets are evidence, referenced from Scylla; `*-it-*`/bench are test | evidence rows in Scylla point at missing objects; media representations must be recomputed | RPO 24 h, RTO hours | `mc mirror` (or volume tar) of the non-test buckets to the same off-machine receiver as Scylla | restore into throwaway MinIO, compare object count and checksums for a sample |
| Qdrant (fingerprint index) | 320 MB | Reconstructable from MinIO representations, but slowly | search unavailable until re-index | RPO 24 h, RTO hours | Qdrant snapshot API (or volume tar while stopped) to the receiver | restore snapshot into throwaway Qdrant, compare collection point counts |

Recommendation for the next milestone: one nightly job that snapshots MinIO (non-test buckets) and Qdrant to the existing restricted off-machine receiver with the 26-hour freshness alert; Redis excluded. No critical data-loss risk found that justified building this tonight.

## 8. Copied NitKit secrets (retained, not rotated, not printed)

* Location `crawler2/secrets/` (git-ignored by `/secrets/`; also `.env`), directory 0700, files 0600, owner `dhanush`. Includes `tls/ca.key`, `p5-3node/ca.key`, `scylla_admin_password`, `scylla_migrator_password`, per-service passwords, Fingerprinter Scylla passwords.
* Not tracked in git (`git ls-files secrets` empty; tracked `benchmarks/p6-m1/results/*/config.env` hold only non-secret settings). Not bind-mounted into any running container (the ACL files are installed into the Redis volume by an init step).
* Read by host scripts (`benchmarks/p5-live/*.sh` read `scylla_app_password` and `tls/ca.pem`) and by `provision-secrets.sh`. Admin/migrator passwords and `ca.key` are not read by any M1 runtime process.
* Fixed during audit: three `p5-3node` subdirectories were 0775, now 0700 (contents unchanged).
* Residual risks: `ca.key` and the admin/migrator passwords on a second machine widen the blast radius of this laptop (anyone with the user's login or disk can mint server certificates for the cluster or alter schema); a full copy of `secrets/` also lives in `~/anti_piracy/.rollback-2026-12-03/`. Future least-privilege: keep only `ca.pem`, `scylla_app_password` (and reader) on M1; keep CA key and admin/migrator on M2 only; encrypt the disk. Retention decision respected.

## 9. AIO

`/etc/sysctl.d/99-crawler2-scylla.conf` (mtime Dec 2 16:32) sets `fs.aio-max-nr=1048576`. The machine rebooted afterwards (Dec 2 18:24 and Dec 3 17:22); runtime value is 1048576 and `deploy/ops/check-aio.sh --shards 2` reports "fits 18 more shard(s) now, and the setting survives a reboot". Reboot persistence is therefore verified without a deliberate reboot.

## 10. Demo runbook

Topology: M1 runs crawler, Redis (ACL), MinIO, ops API, FilmHub is `192.168.29.136`; M2 runs Scylla (RF=1, TLS + password, one node, **not** highly available).

Start / check (M1):
```
cd ~/anti_piracy/crawler2
docker compose -f docker-compose.yml -f docker-compose.redis-acl.yml up -d      # redis(ACL), minio, scylla(dev), app
docker ps --format '{{.Names}} {{.Status}}'
PYTHONPATH=. .venv/bin/python -I benchmarks/p5-redis-acl/live_acl_check.py        # 27/27
```
Bounded crawl against live Scylla (after M2 is back): `benchmarks/p5-live/job_url_live.sh 90` (throwaway Redis, FilmHub seeds, verified TLS as `crawler2_app`, prints job ids and reads back job-to-URL rows). Stop everything: `docker compose -f docker-compose.yml -f docker-compose.redis-acl.yml down` (no `-v`).

Talk track: crawler workers -> Redis frontier (transient) -> Scylla (durable knowledge) -> MinIO objects -> Fingerprinter -> ops API; FilmHub as the synthetic piracy site with ground truth; click discovery finds the destinations behind JavaScript controls (9 extra on 20 pages, ~0.7 s/click, preliminary).

Do not demo: `/v1/workers`, `/v1/failures/stats` (404 by design, no verified data source), the old Control Center, firewall rules.

Fallbacks: Scylla unreachable -> show FilmHub campaign result JSONs and click-mode table, ops API on Redis, MinIO listing; Redis ACL problem -> rollback command in §4; browser problem -> `click_discovery=off` (`CRAWLER2_WORKERS__BROWSER_ENGINE__CLICK_DISCOVERY=off`).
