# M1 addendum, 2026-12-03 late: verification pass and NitKit-day checklist

No secret values appear here. Companion to `m1-2026-12-03-demo-readiness.md` (its §10 runbook is still the startup procedure).

## 1. Verified in this pass (M1 only)

| Area | Result |
|---|---|
| Git | main = origin/main = `a59edde`, clean tree, no unpushed commits; redirect-hops, click-discovery, ops-http-acl-probe contained in main; `p5/outage-live-script` intentionally unmerged. V015/V016 CQL each have a single commit, unchanged. `_COARSE` maps `REDIRECT_LIMIT` to `stopped`. Tracked files hold only placeholders (`.env.example`, probe templates), no keys or `.env`. |
| Redis ACL (live) | `live_acl_check.py` 27/27 at 20:23 IST: anonymous and wrong password rejected, all identities log in, 11 negatives denied, ops HTTP routes 200/403/401, `/v1/workers` and `/v1/failures/stats` return 404 (unsupported, not implemented: no real data source). |
| MinIO | healthy, read-only root, cap_drop ALL. Now 1192 buckets (was 1042: later Fingerprinter ACL reruns created `fp-it-*`), 36,463 objects. `crawler2-raw`: 262 objects, **all 262 re-read and sha256 equals the key**; no error lines in the MinIO log since recreation. Nothing deleted. |
| Fingerprinter | origin/main = `f41c9d3` (credential support present; ACL suite 210 passed earlier today at this revision, not rerun). Qdrant: 401 without key, 200 with the active key. Bounded processing: P10 integration tests against the real dev stack and real Qdrant (key enforced), flow + publication + verify + recovery + failures: 42 passed. These ran as the Redis `operator` identity because the tests use throwaway prefixes outside the `fingerprinter` ACL scope; the ACL itself rests on the 210-test run. |
| Images | `localhost/crawler2-app:dev` `sha256:64eb0857…` (revision label `0474053`, built Dec 1 21:52) is what runs, and **predates redirect-hops/click-discovery/V015/V016 code**; the app container only runs `crawler2-check` + sleep, and all crawls so far run from the host `env/` at a clean commit. `localhost/crawler2-browser:dev` `sha256:831c96db…` (Dec 2 00:55, label `7b12f0dd`) likewise. Added tag `localhost/crawler2-app:rev-a59edde` (`sha256:96eefea0…`, revision label `a59edde767e9`, contains the merged code); `:dev` and the running containers were not touched. Recreating `app` onto the new image is a deliberate step for the owner (`docker compose ... build app && up -d --no-deps app`), not done pre-demo. |
| Secrets | `secrets/` 0700, files 0600, git-ignored, none bind-mounted in any container; `ca.key`, admin and migrator passwords retained, not rotated. `.rollback-2026-12-03/` kept (0700). Remove it after the demo with the owner's yes. |

## 2. Rehearsal on the M1 DEV Scylla (not NitKit, not live evidence)

`benchmarks/p5-live/dev_rehearsal_1.sh` then `_2.sh`: throwaway Redis, throwaway keyspace `c2_rehearsal` migrated 1..16 on the dev node, real MinIO, real `crawler2-discover` / `crawler2-worker` / `crawler2-storage relay` / `crawler2-extract` processes, FilmHub seeds, strict mode and SSRF allow-list unchanged (`localhost` was added to the allow-list for the local title-flip page only). `click_discovery=auto` was set, but seeds route to the HTTP queue, so the browser/click path was **not** exercised here (it is covered by the FilmHub evaluation and the browser tests).

Readback with cqlsh after the runs: 4 jobs; `crawl_job_urls` 7 rows; `movie-026` associated with job A (15:03:32Z) and job B (15:06:19Z), both rows kept; 3+2+1+1 attempts, all `ok`, 0 lost, 0 tracebacks in worker/extract logs; outbox fully published; extraction wrote `page_extracts`, `page_metadata_current` (baseline), 137 links, `processed_events`; a page whose only change was `<title>` produced one `page_metadata_changes` row (`old=ONE`, `new=TWO`, extractor `p5-extract/v1`, observed_at, observation ids) and still has a single `page_revisions_by_url` row. No media rows (FilmHub pages yield none in this path), so the Fingerprinter was not driven from crawler output; that remains an operator step.

## 3. Blocked until NitKit is back

NitKit `192.168.29.226` answered "No route to host" on one probe at 20:3x IST; not probed again. Not done: TLS/auth/role check on the live node, live schema 16 confirmation, `navigation.status` consumer check by NitKit (`redirect_limit` value), live V015/V016 worker run, live crawl-to-Scylla readback, Fingerprinter result against live Scylla, ops API traces against a live job.

## 4. Sequence when NitKit is up (about 15 minutes, no migration)

```
cd ~/anti_piracy/crawler2
nc -vz 192.168.29.226 19042
benchmarks/p5-live/app_least_privilege.sh          # TLS + crawler2_app, no DDL, no cross-keyspace
benchmarks/p5-live/job_url_live.sh 90              # real worker, V015 rows, prints job ids
PYTHONPATH=. env/bin/python -I benchmarks/p5-live/readback_job_urls.py <job id>   # independent readback
benchmarks/p5-live/title_metadata_live.py          # V016 (read its header first)
PYTHONPATH=. .venv/bin/python -I benchmarks/p5-redis-acl/live_acl_check.py        # still 27/27
```
Never run relay/extract/admit from M1 against the live keyspace (shared relay checkpoints). The extraction-worker V016 path must therefore be exercised by NitKit or on a throwaway keyspace; this addendum's rehearsal is that evidence on the dev node.
