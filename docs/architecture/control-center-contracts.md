# Control Center operational contracts — audit (Current Phase 5, 2026-12-01)

Audit only. **No API was built or changed.** Author: Dhanush-Ubuntu session (crawler side); Scylla-side facts are NitKit's
and are only cross-referenced. The Control Center (`control_center/`) is a separate, non-Git project; it was read, not
modified.

## 1. How the Control Center reaches crawler2 today (observed)

crawler2 has **no HTTP service API**. The Control Center integrates by:

* **Spawning crawler2 CLIs** as child processes: `crawler2-storage migrate`, `crawler2-discover seeds|search`, and the
  long-running relay / fetch worker / extractor / admission processes (`control_center/cc/procs.py`, `app.py`). Control is
  process start and stop (SIGINT/SIGTERM); there is no pause or resume.
* **Reading Scylla directly** with its own driver (`control_center/cc/scylla.py`, SELECT-only, row-capped at 30 000 per table
  per request). That module has **no TLS or authentication options**, so it cannot talk to a node once auth/TLS is enabled
  (NitKit recorded this as a pre-check for the live migration).
* Its own local HTTP API (`127.0.0.1:8765`) is for its GUI only, not a crawler2 contract.

So the Control Center is a *consumer of CLIs, files and database rows*, not of a service API. That is the gap this audit documents.

## 2. Capability map: what exists, what is partial, what is missing

| Capability (from the Phase 5 brief) | Existing surface | Status |
|---|---|---|
| Health | `crawler2-check` (exit code + JSON log lines for Redis, Scylla, MinIO); per-process Prometheus `/metrics` (`metrics.port` 9100 + a fixed per-role offset: worker-http +1, worker-browser +2, worker-tor +3, extract +4, relay +5, admit +6, resolve +7, probe +8; bound to `127.0.0.1` by default) | **Exists**, process-local |
| Worker status | structured logs (`worker_state`, `worker_stop` with claims/attempts/lost/report_failures), per-role metrics | **Partial**: logs and metrics, no status endpoint |
| Crawl job status | No "job" concept. Frontier counters (`Frontier.stats()`: depth, scheduled, leased, gated/saturated domains, dead letters, admitted/claimed/completed/recovered) and exporter gauges `frontier_depth`, `frontier_scheduled`, `frontier_leased`, `frontier_gated_domains`, `frontier_saturated_domains`, `frontier_dead_letters` | **Partial** (state, not jobs) |
| Start / stop | start a CLI; SIGINT/SIGTERM to stop | **Exists** as process control |
| Pause / resume | none | **Missing** |
| Queue and frontier metrics | exporter (`crawler2-exporter`, also Redis memory/ratio/evictions and stream/consumer-group lag) | **Exists** |
| Domain status | Scylla `domains` and the frontier's domain gates/limits; no query API | **Partial** (data exists, no contract) |
| Failed-URL inspection | `Frontier.dead_letters()`; `crawler2-discover decisions URL` (admission state and recorded decisions) | **Partial**: CLI/library only |
| Page and revision history | Scylla `page_versions_by_url`, `page_revisions_by_url`, `page_observations*` through repositories | **Partial** (library, no API) |
| Redirect history | `redirect_decisions_by_observation`, navigation tables `navigation_by_link_v2`, `…_by_domain_v2`, `…_by_source_page_v2`, `…_blocked_by_domain_v2` | **Partial** |
| Media discovery | `media*` tables and `crawler2-media show` | **Partial** |
| Review candidates (Phase 5) | `review_candidates`, `review_candidate_sightings`; repository reads `get`, `by_domain`, `sightings` | **Partial**; the review-status workflow (`new|confirmed|rejected|ignored`) has **no writer** yet |
| Strict-mode configuration | environment/settings only (`workers.fetch.strict.*`); changes need a worker restart (documented limitation 6) | **Exists, static**; no runtime API |
| Scylla migration status | `crawler2-storage status` (JSON) and `check` (exit code) | **Exists** |
| Scylla node/keyspace/table health, storage metrics, backup/restore status | Scylla-side tooling and docs (NitKit: `scylla-security.md`, `deployment.md`); not exposed through crawler2 | **Not a crawler2 API** |

## 3. Tracing contract (correlation and causation)

Facts, verified in code:

* Every event envelope has `correlation_id` (optional) and `causation_id` (an `EventId`, the event that caused this one).
  They are distinct fields with distinct meanings; no new scheme was introduced.
* **A `correlation_id` is minted per recorded fetch attempt** (`crawler2/crawlers/recorder.py`, decision **D-P14-5**) and
  propagated by the consumers: extraction copies it and sets `causation_id` to the cause's `event_id`
  (`extraction/service.py`), the media resolver copies it, and the admission handler passes both into review-candidate rows
  (`causation_id` = the `urls.discovered` event id, `correlation_id` = its correlation id, nullable).
* **Redelivery keeps the identity.** The outbox stores and replays the same envelope bytes, and handlers are idempotent on
  `event_id`, so a retried *delivery* of an event carries the original correlation and causation ids.
* `crawler2-trace` follows a chain by correlation id; propagation stops past the media registry (register item TR-1).

**Finding, needs a decision.** A frontier **task retry** (a new fetch attempt of the same task) mints a **new** correlation id,
by the documented design above. The Phase 5 brief says "retries must retain the original correlation ID". If "retry" means event
redelivery, that already holds; if it means a retried fetch of the same URL task, it does **not**, and the attempts of one task
are not linked by a shared correlation id (they are linked by `url_id`/task context and the attempt history instead). Options:
keep the approved per-attempt design (current), or add a task-level correlation carried in the frontier task context. **Nothing
was changed**; the choice is the owner's, because it changes an approved decision.

## 4. Requirements for any future Control Center API (not implemented)

1. No arbitrary CQL execution through a service; reads are named, bounded queries (the Control Center's own `CAP` row limit is
   the right order of magnitude).
2. Authenticated TLS to Scylla using a least-privilege role (`reader` for dashboards, never `admin`/`migrator` for runtime views);
   `control_center/cc/scylla.py` must gain auth/TLS before the live migration.
3. Control actions are bounded commands on named roles (start, stop, later pause/resume), each audited; configuration changes
   that need a restart say so.
4. **No database-reset endpoint** until fresh admin authentication, an exact confirmation phrase, a final confirmation and a
   durable audit log exist. Today the Control Center's sandbox reset drops only the `crawler2_demo` keyspace (asserted in code);
   crawler2 itself exposes no reset. The V1 "Clear stored state" confirmation in the Control Center applies to the V1 Redis, not
   to the V2 keyspace.
5. The Control Center must not become a source of truth: it reads crawler2/Scylla state, it does not keep its own copy.
6. `/metrics` stays loopback unless a private interface address is configured; never a public bind.

## 5. Network usage

Recommendation: use existing tools, build nothing custom in this phase. Ubuntu hosts: per-interface counters (`vnstat`, not
installed on Dhanush-Ubuntu; nftables/iptables counters if a firewall is applied); Windows: NetLimiter; router/ISP WAN counters
for the whole-site total. For a later Control Center page, the missing piece is a read-only adapter that reads those counters
(for example `vnstat --json`) per host; that is future work and is not a crawler2 responsibility.

## 6. What remains

Decide the correlation question (section 3); give the Control Center auth/TLS and a `reader` role before the live migration;
design a small read-only crawler2 query layer (named queries over the existing repositories) if a service API is wanted; add a
writer for `review_status`; add pause/resume only with a frontier-level design.
