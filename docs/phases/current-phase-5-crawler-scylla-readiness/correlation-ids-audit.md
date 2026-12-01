# Task-level correlation IDs — audit and proposed V012 contract (Current Phase 5)

Status: **audit and proposal only. Nothing is implemented.** Direction given by the owner (recommendation, 2026-12-01):
task-level `correlation_id`, per-execution `attempt_id`, `causation_id` unchanged, and a `crawl_job_id` above them.
Author: Dhanush-Ubuntu (crawler side). The Scylla side (V012) is NitKit's. The approved contract it would change is
decision **D-P14-5** ([p14 decisions](../p14-production-hardening/decisions.md)); nothing here replaces it until the owner
approves and both repositories agree.

## 1. Current state (verified in code and schema)

| Item | Today |
|---|---|
| `correlation_id` | `CorrelationId` (`contracts/ids.py`, allocated id); optional field of the event envelope. **Minted once per recorded fetch attempt** (`crawlers/recorder.py:213`, D-P14-5). Copied by extraction (`extraction/service.py:285`, with `causation_id` = the cause's `event_id`) and the media resolver (`media/resolver.py:587`); read by the admission handler. |
| Persisted where | `outbox` (V001, `uuid`), `review_candidates` and `review_candidate_sightings` (V011, `text`, nullable). **Not** in `fetch_attempts*`, `navigation_*_v2` or the page tables. |
| `attempt` identity | `FetchAttemptId.new()` per recorded attempt (`recorder.py:120`); stored as `fetch_attempt_id` in `fetch_attempts`, `fetch_attempts_by_url`, `fetch_attempts_by_domain_day`, `navigation_by_link` and as `fetch_attempt_id` + `attempt_id` (V010, `uuid`) in the v2 navigation tables. |
| Attempt *number* | `Claim.attempt` in the frontier (1-based, counts every claim including crashed ones). Not stored in Scylla (`fetch_attempts` has `failed_attempt int` only). |
| Frontier task | Redis task hash fields: `url, dom, q, pri, att, ctx, st, tok, lex, cat`. **No correlation field.** `ctx` is opaque and exists only for strict-navigation (context) tasks; plain per-URL tasks have none. |
| `crawl_job_id` | **Does not exist anywhere** in code or schema. |
| Redelivery of one event | keeps its ids (outbox replays the same envelope bytes; handlers idempotent). |

So a task retry (new attempt) gets a new correlation id, and the attempts of one task are only linkable through `url_id`/task key.

## 2. Proposed semantics (the owner's recommendation, made concrete)

* `correlation_id` = one logical task lifecycle; created when the task is first admitted; constant across retries, requeues,
  worker recovery, fetch, extraction, classification and persistence.
* `attempt_id` = one execution attempt (the existing `FetchAttemptId`); new for every attempt. A redirect hop inside one fetch is
  not a new attempt. `attempt_number` = `Claim.attempt`.
* `causation_id` = the direct causing event (unchanged). A discovered link that becomes its own task gets its own new
  `correlation_id`; the parent's correlation id is kept as provenance (see 4.3).
* `crawl_job_id` = grouping of tasks of one campaign (deferred to a second step, section 5).

## 3. What the crawler side would change (minimal, nothing rewritten)

1. **Frontier (small Lua + model change).** `Admission` gains `correlation_id` (default: a new `CorrelationId` per admission);
   `admit.lua` stores it as field `cor` **only when it creates the task** (a duplicate admission must not overwrite it);
   `claim.lua` returns it and `Claim.correlation_id` exposes it. `fail`/`defer`/`recover` need no change because they keep the
   same task hash. Tasks admitted before the change have no `cor`: the worker falls back to today's behaviour (mint per attempt),
   so a rolling upgrade is safe. Only two non-test `Admission(` construction sites exist (`frontier/model.py:90`,
   `discovery/admission.py:264`).
2. **Recorder.** Use `claim.correlation_id` instead of `CorrelationId.new()`; keep a new `fetch_attempt_id` per attempt; pass
   `attempt_number`.
3. **Admission handler (review candidates).** Stores the task-level `correlation_id` already present on the envelope (no change
   needed) and, new, the `attempt_id` of the attempt that produced the page (resolved through the existing
   `PageObservationRepository` lookup of `page_observation_id`; to be verified before coding).
4. **Trace tool and docs.** `crawler2-trace` by correlation now spans retries; D-P14-5 is superseded by a new decision record.

Events and contracts: no new envelope field is needed for steps 1–3 (`correlation_id` already exists).

## 4. Proposed V012 contract (for NitKit to review; the answers to the questions asked)

Principles: additive only (`ALTER TABLE ... ADD` and one new table), no key changes, V001–V011 untouched, all new columns nullable
(old rows stay null).

**(a) Field names and types.** `correlation_id uuid` and `attempt_id uuid` (the `.uuid` of the typed ids, as the outbox and the V010
`attempt_id` already do), `attempt_number int`. `crawl_job_id` is **not** in this V012. The existing V011 `correlation_id text`
columns stay as they are (do not alter them); the crawler keeps writing the typed-id string there. *Open for NitKit: whether
mixing `text` (V011) and `uuid` (new) is acceptable, or whether the new review-candidate columns should also be `text` for
uniformity.*

**(b) Which tables.**

| Table(s) | Change | Why (access pattern) |
|---|---|---|
| `fetch_attempts`, `fetch_attempts_by_url`, `fetch_attempts_by_domain_day` | add `correlation_id uuid`, `attempt_number int` | an attempt row knows its task |
| **new** `attempts_by_correlation` | `PRIMARY KEY ((correlation_id), started_at DESC, fetch_attempt_id)`; columns `url_id`, `domain_id`, `attempt_number`, `outcome` (text), `finished_at` | **"everything about this task"** and "all attempts of this task" by one id |
| `navigation_by_link_v2` (and the other v2 navigation tables, same writer) | add `correlation_id uuid` | navigation rows join to the task; the lookup by correlation goes through `attempts_by_correlation` on `attempt_id`, so no extra index |
| `review_candidates`, `review_candidate_sightings` | add `attempt_id uuid` (and `attempt_number int` if available) | which attempt produced the lead |
| page observation / version tables | **not** changed now | reachable through `attempts_by_correlation` → attempt → observation; add later only if a query needs it |

**(c) Sighting identity.** Keep `sighting_id` inputs exactly as they are (`candidate_id | correlation_id | seen_at`). With a task-level
correlation id a retry of the same task produces the same correlation id, but its `seen_at` (event time) differs, so retries are
still distinct sightings and a **redelivery** is still idempotent. Adding `attempt_id` to the identity would add nothing and would
change existing sighting ids. `attempt_id` is stored as a plain column.

## 5. Phasing

* **Step 1** (this proposal): task-level `correlation_id`, `attempt_id`/`attempt_number` persisted where listed, `attempts_by_correlation`.
* **Step 2**: `crawl_job_id`. It needs a place to originate (the seed/search import commands), a Redis task field (`job`) and
  propagation to discovered children through the event envelope `metadata` map (already part of the envelope, so no contract
  change), then a V013 column and a `by_job` access path. Not started; needs its own design.

## 6. Tests required before it can be called done

Frontier: admit → claim carries `cor`; `fail`, `defer`, lease expiry and recovery keep it; a duplicate admission does not overwrite
it; plain and context tasks; a legacy task without `cor` falls back. Recorder: two attempts of one task share `correlation_id`
and differ in `fetch_attempt_id`. Extraction/resolver propagation unchanged. Real Scylla (isolated TLS node): attempts of one task
are listed by `attempts_by_correlation`, the review-candidate row has the attempt id, and NitKit **independently reads the rows back**
across machines. Process-level: a task that times out once and then succeeds shows two attempt rows with one correlation id.
Existing suites (frontier ×3, crawler tier, default suite, mypy, ruff) must stay green.

## 7. Risks and decisions needed

* This changes an **approved** decision (D-P14-5) and the meaning of `correlation_id` for everything downstream; the Control
  Center and any dashboards grouping by correlation will see longer chains.
* A Lua change in the frontier (small, but the frontier is the most stability-critical component): needs the full frontier suite
  and the process-level lease/outage runs repeated.
* Owner decisions: approve the semantics (section 2), the V012 scope (section 4) and the phasing (section 5). **Order of work, as for
  V011:** NitKit pushes the V012 migration and repository support first; the crawler side is implemented only after that is agreed.
