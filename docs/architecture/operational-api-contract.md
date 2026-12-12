# crawler2 operations API (`crawler2-ops`)

The HTTP service Control Center talks to. Everything below is **implemented**; routes are declared in
`crawler2/ops_api/server.py` and backed by `ops_api/backend.py` (Scylla), `redis_backend.py` (frontier),
`crawldata_backend.py` (crawl data), `evidence_backend.py` (evidence). The capability map it builds on is
[control-center-contracts.md](control-center-contracts.md).

Run it with `crawler2-ops serve --tokens FILE [--host 127.0.0.1] [--port 8765] [--tls-cert PEM --tls-key PEM]` and issue
tokens with `crawler2-ops token --tokens FILE --name NAME --scope ops:read [--scope ops:control] [--scope ops:admin]`.

## Rules

* One small read-mostly HTTP service per host (`crawler2-ops`, standard library only, no web framework dependency), bound to loopback by default; **a non-loopback bind without `--tls-cert/--tls-key` is refused**.
* **No arbitrary Redis commands, no arbitrary CQL.** Every endpoint maps to one fixed library call (`Frontier.stats()`,
  `Frontier.dead_letters()`, repository reads, `crawler2-storage status`).
* Authentication: bearer token per consumer, three scopes that do **not** imply each other: `ops:read` (all GETs), `ops:control` (pause/resume,
  review status) and `ops:admin` (the guarded sandbox reset only; added 2026-12-02). Tokens come from `crawler2-ops token`; only SHA-256 hashes are stored, in a 0600 file (a root-owned file that only its group can read, mode 0440 or 0400, is also accepted: that is how a container runtime delivers a secret file; any access for others or any group write is refused). TLS is required off-loopback; the service uses its own least-privilege Scylla `reader` role (plus the
  `app` role only for the review-status writer) and its own Redis ACL user. It must not reuse the worker credentials.
* Every response carries `request_id`; every mutating call is idempotent and recorded as an event (who, what, when).
* Identifiers follow the correlation model: `crawl_job_id` (campaign; propagated since V014, with the many-to-many job-to-URL association of V015), `task_id`,
  `correlation_id` (logical task lifecycle), `attempt_id` (one execution), `event_id`, `causation_id`.

## Surface

Scopes: `ops:read` for every `GET` except health, `ops:control` for pause/resume, run limits and review status,
`ops:admin` for the sandbox reset.

| Method and path | Scope | Purpose |
|---|---|---|
| `GET /v1/health` | none | liveness (process up) |
| `GET /v1/ready` | read | Scylla (and schema version), Redis and MinIO each probed with the service's own connection settings. Always HTTP 200 while the service answers; read `data.status` (`ready` or `not_ready`) and `data.dependencies.{scylla,redis,minio}.status` (`healthy`, `unavailable` with a `reason` code such as `connection_failed`, `timeout`, `authentication_failed`, `access_denied`, `tls_failed`, `bucket_missing`, `not_configured`, `unexpected_response`, `error`, or `schema_outdated` for Scylla). Exception text is never returned. Checks are bounded (MinIO 5 s, overall 12 s). The service refuses to start if Scylla is unreachable at boot. |
| `GET /v1/workers` | read | worker registry (see below) |
| `GET /v1/frontier` | read | depth per queue, scheduled, leased, gated/saturated domains, dead letters, counters (`Frontier.stats()`) |
| `GET /v1/frontier/dead-letters?limit=` | read | failed tasks with reason |
| `GET /v1/jobs`, `GET /v1/jobs/{crawl_job_id}` | read | campaign registry (V014/V015); status is `finished` or `unknown`, never `running` |
| `POST /v1/pause`, `POST /v1/resume` | control | stop or start claiming, per pool or globally |
| `GET /v1/failures/stats` | read | frontier failure counters (see below) |
| `GET /v1/config/strict` | read | effective strict-navigation mode, allowed domains, `max_external_redirect_hops` (changing it needs a worker restart) |
| `GET /v1/review-candidates?domain=&status=` | read | review candidates with sightings (domain required, at most 200) |
| `POST /v1/review-candidates/{id}/status` | control | `new` / `confirmed` / `rejected` / `ignored` (the writer uses the `app` Scylla role) |
| `GET /v1/trace/correlation/{correlation_id}` | read | attempts of one logical task, ordered, with outcomes (navigation rows not included) |
| `GET /v1/trace/attempt/{attempt_id}` | read | one attempt (summary; navigation not included) |
| `GET /v1/evidence?target_id=&month=YYYY-MM` | read | evidence items of a target in a month (both parameters required) |
| `GET /v1/evidence/{evidence_id}` | read | candidate dossier, finalized versions and the provenance chain; absent links are reported as `present: false` |
| `GET /v1/evidence/{evidence_id}/audit?limit=` | read | audit trail (default 100, at most 500) |
| `GET /v1/domains`, `/v1/domains/{id}`, `/v1/domains/{id}/urls`, `/v1/domains/{id}/stats?cap=` | read | crawl data, see below |
| `GET /v1/urls/{id}`, `/versions`, `/changes`, `/links`, `/jobs`, `/versions/{vid}/body?max_bytes=` | read | crawl data, see below |
| `GET /v1/run`, `POST /v1/run/start`, `POST /v1/run/clear` | read / control | run limits, see below |
| `POST /v1/sandbox/reset` | admin | guarded sandbox reset, see below |

## Added 2026-12-02: guarded sandbox reset (not in the original proposal)

`POST /v1/sandbox/reset` (`ops:admin`) replaces Control Center's direct `DROP KEYSPACE` and Redis `flushdb()`. The body is exactly
`{"confirm": "reset <sandbox keyspace>"}`; the caller never chooses the target. It is **off unless the service is configured** with a
sandbox keyspace (`crawler2_demo*`, never the live keyspace) and a sandbox Redis namespace (contains `demo`, never the live
namespace). It drops and recreates only that keyspace and removes only `<namespace>:*` keys with SCAN and UNLINK: no FLUSHALL or
FLUSHDB, no arbitrary key deletion, no arbitrary keyspace. Object-store (bucket) cleanup is **not** handled. Every call is audit-logged.
The Scylla role used for it needs DROP/CREATE on that sandbox keyspace only.

## Worker registry and failure statistics (2026-12-04)

`GET /v1/workers` (`ops:read`) lists workers from a **heartbeat registry** in the frontier's Redis namespace
(`crawler2/core/worker_registry.py`; keys `{ns}:fr:wk:i:{worker_id}` HASH with TTL and `{ns}:fr:wk:idx` ZSET). It extends the existing
`WorkerIdentity` (`host:role:pid:instance`, unique by a random instance id) and covers the existing ACL users unchanged
(`crawler2` read/write, `ops` read-only: only `hset expire zadd zrem zrangebyscore del hgetall zrevrange multi exec` are used).

* Only the **crawl pools** (`crawler2-worker --pool http|browser|tor`) register today. Extraction, discovery, intelligence, media-probe,
  finalizer and encoder processes carry identities but **do not heartbeat yet**; they do not appear.
* Heartbeat every 10 s (±10 % jitter); record TTL 30 s; entries older than 300 s are not listed and are pruned by live workers; the index key
  expires 600 s after the last heartbeat anywhere. A Redis outage only logs once; the next successful beat rewrites the whole record.
* Statuses: `online` (starting), `idle`, `busy` (claims in flight), `draining` (stop requested or stopping), `unhealthy` (fetcher unavailable,
  network offline, memory overloaded) and the derived `offline` (heartbeat older than the TTL). A graceful stop deregisters at once;
  `kill -9` shows as `offline` for up to 5 minutes. `runtime_state` carries the raw pool state.
* `current_task` is `{"in_flight": n}` (counts only; no URLs). Query: `status`, `worker_type`, `host_id`, `limit` (1-200), `offset`.
  Response: `items`, `total`, `by_status`, `heartbeat_ttl_s`, `retention_s`, `as_of`, `truncated` (index capped at 1000).

`GET /v1/failures/stats` (`ops:read`) exposes only what the frontier already counts: cumulative counters (`retried`, `exhausted`, `dead`,
`recovered`, `stale`, `deferred`, `anomaly`; not windowed, not reset by restarts), the current dead-letter count, a reason breakdown over a
**sample** of at most 200 dead letters, and `exhausted / (completed + exhausted)` (null with no data). Per-domain or per-window failure
statistics would need an aggregation over Scylla attempt records and are **not** provided (the earlier `?window=` idea is not implemented).

## Added 2026-12-08: read-only crawl data (for Control Center's Crawl Data explorer)

All `ops:read`, all `GET`, implemented in `crawler2/ops_api/crawldata_backend.py` with the app role's existing read access. Lists are cursor-paged (`limit` clamped, opaque `after`); every response carries `data` only, no raw bodies and no secrets. Identifiers are the deterministic `domain_id` / `url_id`, so the same site crawled by two stacks has the same id on both.

| Endpoint | Returns |
|---|---|
| `GET /v1/domains?limit=&after=&q=` | domains in token order (stable, not alphabetical); `q` filters on the host name and examines a bounded number of rows per call, `next` continues |
| `GET /v1/domains/{id}` | one domain |
| `GET /v1/domains/{id}/urls?limit=&after=` | pages of a domain across its 64 `urls_by_domain` shards; `after` = `<shard>:<url_id>` |
| `GET /v1/urls/{id}` | current state: last observation, status, content type, etag, latest page version, correlation id |
| `GET /v1/urls/{id}/versions` | `page_versions_by_url` rows (digest, size, first/last seen) over the recent months |
| `GET /v1/urls/{id}/changes` | `page_metadata_changes` (field, old, new, observed at) |
| `GET /v1/urls/{id}/links?direction=` | outgoing links (`links_by_page_version`) or inbound links (`inlinks_by_url`) |
| `GET /v1/urls/{id}/jobs` | crawl jobs that touched the URL (`crawl_jobs_by_url`) |

Two further read endpoints were added later:

* `GET /v1/domains/{id}/stats?cap=` counts a domain's known pages by summing its 64 `urls_by_domain` shards, stopping at `cap`
  (default 10000, at most 100000); the answer carries `pages`, `at_least` (true when the cap was reached) and `cap`.
* `GET /v1/urls/{id}/versions/{vid}/body?max_bytes=` returns the stored **text** of one page version, read from MinIO by its content
  digest and capped at `max_bytes` (default 262144, at most 1000000); the version is looked up over up to 36 months of
  `page_versions_by_url`. It answers `501` when the service has no object-store credentials. Show the result as source, never as a page.

No re-crawl or write endpoint exists; "next scan" is not stored (the revisit gate is a fixed interval). Tests: `tests/unit/ops_api/test_crawldata_api.py`.

## Added 2026-12-09: run limits (`/v1/run`)

Same contract as the V1 crawler: a crawl ends at whichever comes first of a page cap, a time limit or URL exhaustion; with neither set the run is indefinite. State is the hash `<namespace>:fr:run`, time comes from Redis `TIME`. Implemented in `crawler2/frontier/runlimits.py`, `ops_api/redis_backend.py`, `ops_api/server.py`; tests `tests/unit/frontier/test_runlimits.py`.

| Endpoint | Scope | Does |
|---|---|---|
| `GET /v1/run` | `ops:read` | `state` (`none`, `running`, `stopped`, or `exhausted` when running with an empty frontier), `max_pages`, `runtime_minutes`, `pages`, `started_at`, `deadline`, `seconds_left`, `stopped_reason` (`max_pages`, `time_limit`, `url_exhaustion`) |
| `POST /v1/run/start` `{max_pages, runtime_minutes}` | `ops:control` | begins a run: the page counter restarts at 0; both `null` = indefinite. Body may hold only those two keys (whole numbers or null) |
| `POST /v1/run/clear` | `ops:control` | removes the limits and the counter |

Workers count one page per fetch and check the limits about once a second. A hit marks the run `stopped` and pauses the frontier globally (pause reason `run_limit:<reason>`); leases already held finish, the frontier keeps its contents, and a later `resume` or a new `start` continues the same crawl. The cap can be overshot by the claims in flight at that moment. Without a started run nothing is limited: an unbounded non-strict crawl keeps going until the frontier is empty, so start a run with a limit for any external crawl.

Redis ACL (secure deploy only, `deploy/secure/redis.acl.template`): the `ops` user gains `%RW~<ns>:fr:run` and `+hget +del +time`. Redis instances provisioned by Control Center use one `requirepass` and no ACL users, so nothing needs changing there.

Verified live 2026-12-09 (external workgroup, 150-page cap): the run stopped at exactly 150 pages, `stopped_reason=max_pages`, frontier paused with `{'*': 'run_limit:max_pages'}`.

## Not implemented

Windowed / per-domain failure statistics; worker heartbeats for non-crawl worker kinds.
