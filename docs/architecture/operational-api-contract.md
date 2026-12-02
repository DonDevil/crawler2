# crawler2 operational API: proposed contract for Control Center (Phase 5, Report O)

**Partially implemented (2026-12-02, M2): endpoints marked IMPLEMENTED below are Scylla-backed and tested; the Redis-side ones are not implemented.** It builds on the capability map in
[control-center-contracts.md](control-center-contracts.md) (today there is no HTTP service API; Control Center spawns CLIs and
reads Scylla directly). Author: Dhanush-Crawler-Node session, 2026-12-02.

## Rules

* One small read-mostly HTTP service per host (`crawler2-ops`, standard library only, no web framework dependency), bound to loopback by default; **a non-loopback bind without `--tls-cert/--tls-key` is refused**.
* **No arbitrary Redis commands, no arbitrary CQL.** Every endpoint maps to one fixed library call (`Frontier.stats()`,
  `Frontier.dead_letters()`, repository reads, `crawler2-storage status`).
* Authentication: bearer token per consumer, three scopes that do **not** imply each other: `ops:read` (all GETs), `ops:control` (pause/resume,
  review status) and `ops:admin` (the guarded sandbox reset only; added 2026-12-02). Tokens come from `crawler2-ops token`; only SHA-256 hashes are stored, in a 0600 file. TLS is required off-loopback; the service uses its own least-privilege Scylla `reader` role (plus the
  `app` role only for the review-status writer) and its own Redis ACL user. It must not reuse the worker credentials.
* Every response carries `request_id`; every mutating call is idempotent and recorded as an event (who, what, when).
* Identifiers follow the correlation model: `crawl_job_id` (campaign; propagated since V014, with the many-to-many job-to-URL association of V015), `task_id`,
  `correlation_id` (logical task lifecycle), `attempt_id` (one execution), `event_id`, `causation_id`.

## Surface

| Method and path | Purpose | Backing call today |
|---|---|---|
| `GET /v1/health` | liveness (process up) | none  **IMPLEMENTED (open, no token)** |
| `GET /v1/ready` | Redis, Scylla, MinIO reachable and schema version current | `crawler2-check`, `crawler2-storage status`  **IMPLEMENTED for Scylla and schema version; Redis and MinIO are reported `not_checked`** |
| `GET /v1/workers` | worker state, pool, claims/attempts/lost/report_failures, last heartbeat | worker metrics and `worker_state` events (no status store yet) |
| `GET /v1/frontier` | depth per queue, scheduled, leased, gated/saturated domains, dead letters, counters | `Frontier.stats()` |
| `GET /v1/frontier/dead-letters?limit=` | failed tasks with reason | `Frontier.dead_letters()` |
| `GET /v1/jobs`, `GET /v1/jobs/{crawl_job_id}` | campaign status | **missing**: no job concept  **IMPLEMENTED (V014 registry; status is `finished` or `unknown`, never `running`)** |
| `POST /v1/pause`, `POST /v1/resume` (`ops:control`) | stop/start claiming, per pool or global | **missing**: needs a Redis `paused` flag checked in `claim.lua` |
| `GET /v1/failures/stats?window=` | failure counts by outcome/reason/domain | attempt events / `attempts_by_correlation` (30-day TTL) |
| `GET /v1/config/strict` | effective mode, allowed domains, `max_external_redirect_hops` | settings (read-only; changing it needs a worker restart) |
| `GET /v1/review-candidates?domain=&status=` | list with sightings | `review_candidates` reads  **IMPLEMENTED (domain required, at most 200)** |
| `POST /v1/review-candidates/{id}/status` (`ops:control`) | `new` / `confirmed` / `rejected` / `ignored` | **missing**: no writer for `review_status`  **IMPLEMENTED (writer identity is the app role)** |
| `GET /v1/trace/correlation/{correlation_id}` | all attempts of one logical task, ordered, with outcome and navigation rows | `attempts_by_correlation` (V012)  **IMPLEMENTED (attempts only; navigation rows not included)** |
| `GET /v1/trace/attempt/{attempt_id}` | one attempt and its events | same, plus navigation tables  **IMPLEMENTED (summary only; navigation not included)** |

## Added 2026-12-02: guarded sandbox reset (not in the original proposal)

`POST /v1/sandbox/reset` (`ops:admin`) replaces Control Center's direct `DROP KEYSPACE` and Redis `flushdb()`. The body is exactly
`{"confirm": "reset <sandbox keyspace>"}`; the caller never chooses the target. It is **off unless the service is configured** with a
sandbox keyspace (`crawler2_demo*`, never the live keyspace) and a sandbox Redis namespace (contains `demo`, never the live
namespace). It drops and recreates only that keyspace and removes only `<namespace>:*` keys with SCAN and UNLINK: no FLUSHALL or
FLUSHDB, no arbitrary key deletion, no arbitrary keyspace. Object-store (bucket) cleanup is **not** handled. Every call is audit-logged.
The Scylla role used for it needs DROP/CREATE on that sandbox keyspace only.

## Not implemented (owner: Redis side, M1)

`/v1/workers`, `/v1/frontier`, `/v1/frontier/dead-letters`, `POST /v1/pause|resume`, `/v1/failures/stats`, `/v1/config/strict`.
They are not routed (404) and not stubbed with fake data.

## Outstanding implementation (original list, with status)

1. The service itself: **done for the Scylla side**; its own Redis ACL identity is not defined yet.
2. Pause/resume flag in the frontier claim path.
3. `crawl_job_id` propagation and a job registry: **done** (V014, see the Phase 5 report).
4. A review-status writer: **done** (`set_review_status`).
5. A worker status store (heartbeats) instead of log scraping.
6. Control Center's own Scylla and Redis clients cannot yet authenticate (no TLS/credentials options): independent of this API.
