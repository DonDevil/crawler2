# crawler2 operational API: proposed contract for Control Center (Phase 5, Report O)

**Contract only. Nothing in this document is implemented.** It builds on the capability map in
[control-center-contracts.md](control-center-contracts.md) (today there is no HTTP service API; Control Center spawns CLIs and
reads Scylla directly). Author: Dhanush-Crawler-Node session, 2026-12-02.

## Rules

* One small read-mostly HTTP service per host (`crawler2-ops`, not yet written), bound to an internal interface only.
* **No arbitrary Redis commands, no arbitrary CQL.** Every endpoint maps to one fixed library call (`Frontier.stats()`,
  `Frontier.dead_letters()`, repository reads, `crawler2-storage status`).
* Authentication: bearer token per consumer, two scopes: `ops:read` (all GETs) and `ops:control` (pause/resume,
  review status). TLS is required off-loopback; the service uses its own least-privilege Scylla `reader` role (plus the
  `app` role only for the review-status writer) and its own Redis ACL user. It must not reuse the worker credentials.
* Every response carries `request_id`; every mutating call is idempotent and recorded as an event (who, what, when).
* Identifiers follow the correlation model: `crawl_job_id` (campaign, **not yet propagated, see gaps**), `task_id`,
  `correlation_id` (logical task lifecycle), `attempt_id` (one execution), `event_id`, `causation_id`.

## Surface

| Method and path | Purpose | Backing call today |
|---|---|---|
| `GET /v1/health` | liveness (process up) | none |
| `GET /v1/ready` | Redis, Scylla, MinIO reachable and schema version current | `crawler2-check`, `crawler2-storage status` |
| `GET /v1/workers` | worker state, pool, claims/attempts/lost/report_failures, last heartbeat | worker metrics and `worker_state` events (no status store yet) |
| `GET /v1/frontier` | depth per queue, scheduled, leased, gated/saturated domains, dead letters, counters | `Frontier.stats()` |
| `GET /v1/frontier/dead-letters?limit=` | failed tasks with reason | `Frontier.dead_letters()` |
| `GET /v1/jobs`, `GET /v1/jobs/{crawl_job_id}` | campaign status | **missing**: no job concept |
| `POST /v1/pause`, `POST /v1/resume` (`ops:control`) | stop/start claiming, per pool or global | **missing**: needs a Redis `paused` flag checked in `claim.lua` |
| `GET /v1/failures/stats?window=` | failure counts by outcome/reason/domain | attempt events / `attempts_by_correlation` (30-day TTL) |
| `GET /v1/config/strict` | effective mode, allowed domains, `max_external_redirect_hops` | settings (read-only; changing it needs a worker restart) |
| `GET /v1/review-candidates?domain=&status=` | list with sightings | `review_candidates` reads |
| `POST /v1/review-candidates/{id}/status` (`ops:control`) | `new` / `confirmed` / `rejected` / `ignored` | **missing**: no writer for `review_status` |
| `GET /v1/trace/correlation/{correlation_id}` | all attempts of one logical task, ordered, with outcome and navigation rows | `attempts_by_correlation` (V012) |
| `GET /v1/trace/attempt/{attempt_id}` | one attempt and its events | same, plus navigation tables |

## Outstanding implementation (not done)

1. The service itself and its Redis/Scylla identities.
2. Pause/resume flag in the frontier claim path.
3. `crawl_job_id` propagation and a job registry (needs a schema change: coordinate with the Scylla owner).
4. A review-status writer.
5. A worker status store (heartbeats) instead of log scraping.
6. Control Center's own Scylla and Redis clients cannot yet authenticate (no TLS/credentials options): independent of this API.
