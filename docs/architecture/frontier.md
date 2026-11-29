# Frontier (current state)

The frontier decides **what is executable now, on which execution queue,
and who owns it**. It is an execution scheduler over Redis, not a record
of the web: it forgets a URL as soon as its task ends. Full design,
data model and measured results:
[P3 phase document](../phases/p03-frontier-scheduling/p3-frontier-scheduling.md).
Decisions: [ADR-015](../adr/ADR-015-frontier-execution-model.md) (queues,
shared gate, eligible-domain index), [ADR-016](../adr/ADR-016-frontier-task-lifecycle.md)
(task lifecycle, dedup, retries, admission), [ADR-019](../adr/ADR-019-frontier-domain-inflight-limit.md)
(per-domain in-flight limit).

```
 P6/P7 admission (reads Scylla history)          P4 workers (one per queue)
        │ admit(UrlRef, queue, priority, not_before)     │ claim(queue) ─ heartbeat ─ complete | fail | defer
        ▼                                                ▼
 ┌──────────────────────────── Redis  {ns}:fr:* ─────────────────────────────┐
 │ task:{url_id}  one hash per ACTIVE task (the only dedup record)           │
 │ scheduled      future work, retry backoff, deferrals (due-time ZSET)     │
 │ q:{queue}:{domain} + ready:{queue}   ready work + eligible-domain index   │
 │ gate           one politeness gate per domain, shared by all queues       │
 │ inflight/full  leased tasks per domain (all queues); domains at the limit │
 │ leases         lease expiry per claimed task          depth  per-queue   │
 │ dead           recovery-exhausted tasks (TTL, capped)  stats counters     │
 └────────────────────────────────────────────────────────────────────────────┘
        ▲ recover(): expired leases → retry / dead letter; due work → ready (any process)
```

## Interface (`crawler2.frontier`)

| Call | Caller | Result |
|---|---|---|
| `admit(Admission)` / `admit_many` | P6/P7 admission, seeds | `ready`, `scheduled`, `merged`, `duplicate`, `rejected_full` |
| `admission_from_request(CrawlRequested)` | event consumer | P1 event → `Admission` (capability → queue) |
| `claim(queue)` | worker | `Claim` (token, attempt, lease) or `None` |
| `heartbeat(claim)` / `run_with_heartbeat` | worker | renewed `Claim`, or `None` = claim lost |
| `complete(claim)` | worker | `completed` / `stale` |
| `fail(claim, reason, next_queue=None)` | worker | `retry_scheduled` (with time) / `exhausted` / `stale` |
| `defer(claim)` | worker (local outage) | `deferred` / `stale` |
| `recover()` | periodic sweeper, any host | counts of recovered, dead, promoted |
| `set_domain_interval(domain_id, s)` | operator / P7 | politeness override |
| `set_domain_inflight_limit(domain_id, n)` | operator / P7 | in-flight override (0 = unlimited) |
| `stats()`, `dead_letters()`, `audit()` | ops, tests | counts; invariant check |

Every call is one Lua script on Redis `TIME`; every Redis failure raises
`FrontierUnavailableError`.

## Guarantees

- At most one valid owner per task (token CAS); stale reports are no-ops.
- Politeness: two claims on a domain are ≥ its interval apart across all
  queues, workers and hosts, **and** at most `max_inflight_per_domain`
  (default 2) of its tasks are leased at once — one counter for all
  queues and hosts; a crashed worker's slot returns with its lease.
- Strict `(priority, admission order)` among eligible domains of a queue,
  with no visibility window (no `domain_scan_limit`).
- Admitted work is never dropped: new admissions beyond `max_depth` are
  refused explicitly; retries and recoveries never are.
- A crashed worker's task returns after `lease_ttl` + sweep + backoff;
  after `max_attempts` it becomes a dead letter.
- Redis is the only durability: AOF `everysec` in compose. After Redis
  loss, the frontier is rebuilt by admission from Scylla, not restored.

## Operating

- Run `recover()` every `recovery_interval_s` (30 s) from at least one
  process per deployment; more are harmless.
- `stats().depth` per queue is the backpressure signal; `rejected` in
  `stats().counters` shows refused admissions.
- `audit()` scans the whole namespace; use it offline or in tests.

## Per-task context (strict navigation)

Policy semantics are in [strict-navigation.md](strict-navigation.md); this is the frontier mechanics.

`Admission.context = TaskContext(key, payload)` attaches an opaque payload (≤ 8 KiB) and makes the task identity
`(url_id, key)`: Redis task id `url_id` for a plain task, `url_id~<sha256(key)[:16]>` for a contextual one (so two
links to one URL are two tasks; the same link is still `duplicate`/`merged`). The producer uses `key = link_id`,
`payload = Provenance.to_json()`.

* `admit` (Lua arg 12) stores the payload in the task hash field `ctx`; plain tasks are byte-for-byte unchanged.
* `claim` returns it (`Claim.context`, `Claim.task_id`; `Claim.url_id` is always the real URL id). The worker
  rebuilds `Provenance`, starts at `resume_url or claim.url`; an unreadable payload fails closed (`policy_blocked`).
* `fail(..., context=)` (arg 12) / `defer(..., context=)` (arg 8) replace the payload, only for the current lease owner
  (a stale token changes nothing). The worker writes the traversal's consumed hops and resume point, so a retry
  continues at the failed hop and does not charge it twice.
* Lease expiry/crash: recovery keeps the payload as of the last write; hops spent inside the crashed attempt are not
  persisted and are re-walked (same `link_id`, same ceiling).
* The frontier never interprets the payload. Cost: one `HSET` at admit, one optional `HSET` on fail/defer.

## Phase 4 verification

Redis integration (`tests/integration/frontier`, db 9, random namespace per test, `audit()` at teardown; the live
database is never flushed): URL + `link_id` task identity (same URL with different `link_id` is two tasks, the same task is
deduplicated), context survives claim/fail/defer, only the current lease owner can replace it, a retry resumes at
`resume_url`, lease recovery keeps the last written payload. Result with the Phase 4 tree: frontier and crawler
integration 84 passed, 1 failure (`test_e2e.py::test_b51…`) that was a test race, not a frontier defect — fixed;
see [strict-navigation.md](strict-navigation.md#known-limitations-and-open-dependencies) item 12. Phase 4 completion rerun:
full crawler contract + integration suite 133 passed, 22 skipped, 0 failed; `tests/integration/frontier` + navigation
persistence 107 passed. Bounded latency (300 tasks,
one host, Docker Redis): admit/claim/complete median 0.2 ms.
