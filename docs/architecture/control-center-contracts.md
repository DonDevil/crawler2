# Control Center integration

How the separate Control Center (`control`: Master Control, host agent, dashboard) reaches crawler2.

## 1. Surfaces

| Surface | What it gives | Where |
|---|---|---|
| **Operations API** (`crawler2-ops`) | health/readiness, workers, frontier and dead letters, crawl jobs, pause/resume, run limits, failure stats, strict-navigation config, review candidates, traces, evidence, crawl data (domains, pages, versions, changes, links), guarded sandbox reset | [operational-api-contract.md](operational-api-contract.md) |
| **CLIs** the host agent starts as containers or processes | `crawler2-storage migrate/relay`, `crawler2-discover seeds/search/admit`, `crawler2-worker --pool …`, `crawler2-extract`, `crawler2-media …`, … | [usage.md](../../usage.md) |
| **Prometheus metrics** | per-process `/metrics` on `metrics.port` (9100) plus a fixed per-role offset (worker-http +1, worker-browser +2, worker-tor +3, extract +4, relay +5, admit +6, resolve +7, probe +8), bound to `127.0.0.1` by default; `crawler2-exporter` adds queue, lag and Redis SLIs | [observability.md](../operations/observability.md) |
| **Structured JSON logs** | `worker_state`, `worker_stop` (claims, attempts, lost, report failures) and per-component events | stdout of each process |

The Control Center is a consumer: it reads crawler2/Scylla state and keeps no second copy.

## 2. Tracing contract

* Every event envelope carries an optional `correlation_id` and a `causation_id` (the `EventId` of the event that caused it). They are
  distinct fields.
* **`correlation_id` is task-level.** It is set when a frontier task is first admitted (`admit.lua` stores it as `cor` only when the
  task is created, so a duplicate admission never overwrites it) and stays constant across retries, requeues and recovery. Each
  execution has its own `attempt_id` (the `FetchAttemptId`); `attempts_by_correlation` (V012) links the two. Tasks admitted before
  task-level correlation existed have no `cor`; the recorder then mints one per attempt.
* A `crawl_job_id` (V014) groups the tasks of one campaign; the many-to-many job-to-URL association is `crawl_job_urls` /
  `crawl_jobs_by_url` (V015).
* Extraction copies `correlation_id` and sets `causation_id` to the cause's `event_id`; the media resolver copies it; the admission
  handler passes both into review-candidate rows. A redelivered event keeps its original ids (the outbox replays the same envelope
  bytes and handlers are idempotent on `event_id`).
* `crawler2-trace` and `GET /v1/trace/...` follow a chain; propagation stops past the media registry.

## 3. Rules the API follows

1. No arbitrary CQL or Redis commands: reads are named, bounded queries.
2. Scylla access uses a least-privilege role (`reader` for dashboards, never `admin` or `migrator` at runtime), over TLS when the node requires it.
3. Control actions are bounded commands on named roles, each audited; a configuration change that needs a restart says so.
4. No general database-reset endpoint. The only reset is the guarded sandbox reset, which can touch only a configured `crawler2_demo*`
   keyspace and a `demo` Redis namespace.
5. `/metrics` stays on loopback unless a private interface address is configured; never a public bind.

## 4. Network usage

crawler2 does not meter network traffic. Use host tools (`vnstat`, nftables counters, NetLimiter, router counters); a Control Center page
would need a read-only adapter per host, which is not a crawler2 responsibility.
