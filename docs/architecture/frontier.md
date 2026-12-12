# Frontier (current state)

> The measurement scripts and result files named below were removed from the repository with the benchmark folders; the figures are kept as recorded.

The frontier decides **what is executable now, on which execution queue,
and who owns it**. It is an execution scheduler over Redis, not a record
of the web: it forgets a URL as soon as its task ends. Full design,
data model and measured results:
P3 phase document.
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

## Run limits (2026-12-09)

`crawler2.frontier.runlimits.RunLimits` keeps one hash `<ns>:fr:run` next to the frontier: `start(max_pages, runtime_minutes)`, `count()`, `check()`, `clear()`, `status()`. A worker pool calls `check()` about once a second (`crawlers/runtime.py`); when the page cap or the deadline (Redis `TIME`) is reached the run is marked `stopped` and the frontier is paused globally with reason `run_limit:max_pages|time_limit`. Nothing is dropped. Operator interface: `/v1/run` in `operational-api-contract.md`.

## Crawl jobs: task owner vs job-to-URL association

A task carries one `job` field, its **owner**: the job that created it (written only at creation, kept across retries,
leases and recovery). `admit` replies `{outcome, existing_state, existing_job}`, so a producer whose admission was merged
or a duplicate learns whose task covers the URL. The frontier never re-tags a task and never makes one task per job: global
deduplication stays "one active task per URL (or per URL + context)". Which jobs met a URL, and how each fared, lives in
Scylla (`crawl_job_urls`, `crawl_jobs_by_url`, V015) and is written by the admitter and the worker runtime, not by Lua.
Once a task completes it is deleted, so a later job admits a fresh task of its own (a re-crawl) subject to the revisit
window. The correlation id is set at admission and kept for the task's life (`cor` field).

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

## Phase 5 reliability re-verification (2026-12-01, Dhanush-Ubuntu)

Nothing in the frontier was changed. Existing suites (lease recovery, crash points, outage during heartbeat, browser kill,
Scylla outage retried, stale-owner rejection) were re-run unchanged: `tests/integration/frontier` + `tests/unit/frontier`
75 passed ×3, and the crawler tier `scripts/test-crawlers.sh` 134 passed (see strict-navigation.md).

Process-level Redis outage (new, manual, throwaway Redis 7.4.2 with AOF `always`, real `crawler2-worker --pool http`,
`crawler2-storage relay`, `crawler2-extract`, `crawler2-discover admit`, dev-stack Scylla keyspace `c2_p5_acl`, FilmHub):

1. Redis was stopped for ~12 s with the loops running idle, then restarted. `extract` and `admit` logged `poll_failed`
   (`StorageUnavailableError` / connection refused, with a full traceback each time) and kept running; no process exited.
2. A second round (outage 10 s, then a new seed `movie-077` after restart): the frontier counters went admitted/claimed/
   completed 2→3 each, `audit()` returned no problems, `fetch.completed` grew 2→3, both consumer groups
   (`extraction`, `discovery-admission`) ended with pending 0 and lag 0, and the worker reported 1 claim, 0 lost,
   0 report failures. So work seeded after an outage is processed end to end.

Not covered by this run, and not claimed: an outage while a task is leased in a real worker process (covered only by the
existing fixture tests above), a Scylla outage at process level, a long outage beyond the lease TTL with real processes,
and shared two-machine Redis. Observation: each `poll_failed` logs a full stack trace, which is noisy during an outage;
behaviour is correct, log volume is not tuned.

### Outage while tasks are leased, real worker process (2026-12-01, Dhanush-Ubuntu, crawler `354c85a`)

`benchmarks/p5-reliability/lease_outage.py` (result `benchmarks/p5-reliability/results/lease-outage-2026-12-01-dhanush-ubuntu.json`):
throwaway Redis 7.4.2 (AOF `always`), a real `crawler2-worker --pool http --no-record` process, 3 tasks against a loopback
server that holds each response 14 s, so the leases are live when Redis is stopped. One run per scenario.

| Scenario | Lease TTL / outage | Result |
|---|---|---|
| A: outage shorter than the lease | 30 s / 6.1 s (stopped at +4.2 s) | admitted 3, claimed 3, completed 3; **0 duplicate fetches**; no lost claims, 0 report failures; audit empty; 0 dead letters |
| B: outage longer than the lease | 8 s / 20.1 s (stopped at +3.2 s) | **my one run**: admitted 3, claimed **4**, completed 3, **recovered 1**; `/t0` was fetched **twice** (one duplicate fetch), the other two once; the original worker's late `complete` for `/t0` was rejected as a stale owner (1 report failure, no double completion); 4 `heartbeat_unavailable` warnings; audit empty; 0 dead letters; nothing left leased |

**Repeats (NitKit, 4 independent runs of the same script):** A identical every time (3 claimed, 3 completed, 0 duplicates). B was
**timing-dependent**: 3 of 4 runs finished clean with **no** duplicate (claimed 3, completed 3, 4 `heartbeat_unavailable` lines, no lease
lost), 1 of 4 matched my run (claimed 4, one duplicate fetch). So a duplicate fetch in B **can occur** (1 of 4 of NitKit's runs, 2 of
2 of mine: the original run and a re-run after the script fix, whose worker report also shows `complete:stale` 1, the rejected late completion); it is a minority outcome, not the expected one. Safety held in all 8 scenario runs: nothing lost, no double completion,
nothing left leased, 0 dead letters.

Reading it: while Redis is down the worker keeps running and retries its reports and heartbeats; after the outage no task is lost
and none completes twice. When the outage outlasts a lease, the task can be reclaimed and fetched again, which is the documented
**at-least-once** behaviour (duplicates are possible, double completion is not). Whether an expired lease is reclaimed is a race between the worker's own late report and the next recovery sweep (every 3 s here), so the
outcome is not deterministic. Not covered: a Scylla outage at process level, multiple worker processes, Tor/browser pools in this scenario,
outages longer than several recovery sweeps, and heartbeat endurance over minutes or hours (the runs last about 40 s).

## Live activity and durable totals (2026-12-09)

* **All roles register.** Besides the crawl pools, the admit, extract, relay, media (resolve, probe, hash, representations), intelligence (intel, feedback) and
  evidence processes now write a worker-registry record (`<ns>:fr:wk:i:<id>`, heartbeat 10 s) through `ProcessBeat`. They have no queue of their own to compare
  with, so the status is derived from their own Prometheus counters: `busy` while any counter moved in the last 30 s, otherwise `idle`; `claims` carries the
  cumulative counter total and `capabilities` carries `role:<label>`. `worker_type` is the nearest existing identity role, so use `role:` to tell them apart.
  Registration is best effort: a Redis outage or an unreadable setting never stops the role.
* **`<ns>:fr:tot`** (HASH) mirrors every Prometheus counter of a process as deltas (`HINCRBYFLOAT`), field `<counter>_total|label=value,...`, at most 64 series
  per process. Unlike `/metrics` it survives restarts and is readable after every service has stopped. A flush that fails keeps its deltas and retries; a crash
  loses at most one interval (10 s). Read-only consumers need `HGETALL` on the `fr:` prefix; writers need `HINCRBYFLOAT`.
