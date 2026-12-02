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

## 8. Schema-owner review (NitKit, 2026-12-01) — contract acceptable with the changes below; V012 is **not written** until the owner approves

Everything in sections 1–7 that concerns storage was checked against the code and schema; the claims hold. Requested changes, each from something verified:

1. **text vs uuid is acceptable, with one helper.** `str(CorrelationId)` is `cor_<32 hex>` (the `.uuid` is the bare UUID) and `CorrelationId` has no `parse`; V011's text columns therefore hold the *prefixed* string.
   Keep V011 unchanged (no backfill, no ALTER of types) and make the new correlation columns `uuid` (the outbox and the new partition key are uuid). Storage adds one tested helper
   `correlation_uuid(value)` accepting the `cor_`-prefixed text or a UUID, so a review candidate's `correlation_id` can be looked up in `attempts_by_correlation`.
2. **Fewer tables.** Skip `fetch_attempts_by_url` and `fetch_attempts_by_domain_day`: they are derived 30-day views and no read needs the correlation there (the access path is
   `attempts_by_correlation`). Keep: `fetch_attempts` (+`correlation_id uuid`, `attempt_number int`; it is the authoritative row, no TTL), the new `attempts_by_correlation`, **only**
   `navigation_by_link_v2` (+`correlation_id uuid`; the other three v2 tables are denormalised indexes), and `review_candidates` + `review_candidate_sightings` (+`attempt_id uuid`, `attempt_number int`).
3. **Retention of `attempts_by_correlation` was not stated.** Proposed: `default_time_to_live` 30 days, time-window compaction (1-day windows), `gc_grace_seconds` 10800, matching the other
   attempt views. Consequence for the owner: "everything about this task" by correlation works for 30 days; the authoritative `fetch_attempts` row stays but is no longer indexed by correlation afterwards.
4. **Re-runnable migration (tested on Scylla 6.2.3).** `ALTER TABLE … ADD IF NOT EXISTS` is a **syntax error**, and a plain `ADD` of an existing column fails with *"conflicts with an existing column"*,
   so a V012 that stops part-way cannot simply be re-run (V009 had the same weakness). Plan: `CREATE TABLE IF NOT EXISTS` first, then **one multi-column `ALTER … ADD (…)` per table** (each is atomic), and make the
   migrator tolerate exactly that conflict for `ALTER … ADD` statements, with a unit test. Checksums and the version history stay as they are.
5. **Storage signatures (NitKit-owned, keyword-only, default `None`, so existing callers are unaffected).** `FetchAttemptRepository.record(attempt, *, event=None, correlation_id=None, attempt_number=None)`
   (the optional `event` cannot be the source: it may be absent); `ScyllaNavigationRepository.record(…, correlation_id=None)`; `ReviewCandidate` gains `attempt_id` and `attempt_number` (nullable). The
   `attempts_by_correlation` row is a derived write in the same concurrent group as the existing derived tables; `record` is idempotent, so a retry after a partial failure converges. Cost: one extra derived row per attempt.
6. **Accepted as proposed:** sighting identity unchanged (`attempt_id` is a plain column); `crawl_job_id` deferred with **no reserved columns**; additive-only, nullable, no key changes; order of work (V012 and storage support first, crawler second).

**Tests NitKit will add with V012:** migration registry and the upgrade-path test; the migrator re-run tolerance (unit); two attempts of one task listed in order by `attempts_by_correlation`; legacy rows read back with null new columns; the
`correlation_uuid` round trip; review-candidate sightings of two attempts of one task (same correlation, different `attempt_id`, both kept).

## 9. `crawl_job_id` design (step 2; schema-owner review done 2026-12-02: envelope field first-class, day bucket agreed; crawler side and V014 storage implemented, repository wiring in the crawler pending)

**Semantics.** A crawl job is **one operator-initiated run that admits URLs**: one `crawler2-discover seeds` run, one `search` run (each `--every` repetition is a new job), or one future API-started run. It is a *grouping above tasks*, nothing else:
`crawl_job_id` (campaign) ⊃ `task_id`/`correlation_id` (one task lifecycle) ⊃ `attempt_id` (one execution). Not a new correlation for events and not a replacement for any of them.

* Minted **once, at the origin command**, as an allocated id (`CrawlJobId`, same pattern as `CorrelationId` in `contracts/ids.py`). The crawler never invents one for a task that has none: a task without a job stays `None`.
* **Children inherit.** A link discovered while crawling a job's task is admitted into the *same* job; one hop or ten, the id is copied, never re-minted (the parent's `correlation_id` stays provenance only, §4.3).
* **A task has one owner job; URLs have many jobs.** The frontier still refuses to overwrite a task on duplicate admission, so the *task* (and its attempt rows) keeps the job that created it. That is the owner, **not** the whole truth about which jobs met the URL: since V015 every job-tagged sighting is also recorded in the many-to-many association of section 10. (Superseded design, kept for history: "first job wins, job B's sighting is lost" was the V014-only behaviour and is no longer the permanent design.)
* Legacy/absent: tasks, attempts and rows written before this change have `crawl_job_id` NULL, and a claim without a `job` field reads as `None` (same fallback as `cor`).

**Propagation (crawler side, mine).** `seeds`/`search` mint the id and pass it to admission → Redis task hash field `job` (`admit` script, returned by `claim`; `Claim.crawl_job_id`) → recorder (keyword, default `None`) → fetch attempt storage → emitted event envelope → extraction/media/admission copy it to child tasks. **Open choice for NitKit:** carry it in the envelope as the already-existing `metadata["crawl_job_id"]` (no contract version change, untyped) or as a first-class optional `EnvelopeHeader.crawl_job_id` (typed, additive). Recommendation: first-class optional field, because the operational API filters by it; the codec must keep decoding old envelopes without it.

**Schema (V014, additive, nullable, no key changes, `ALTER … ADD (…)` once per table as in V012):**

| Change | Why |
|---|---|
| `fetch_attempts ADD (crawl_job_id uuid)` | authoritative row says which job caused it |
| `review_candidates ADD (crawl_job_id uuid)`, `review_candidate_sightings ADD (crawl_job_id uuid)` | candidates found by a job |
| `navigation_by_link_v2 ADD (crawl_job_id uuid)` | navigation rows of a job |
| `CREATE TABLE attempts_by_crawl_job` PK `((crawl_job_id, day), started_at, fetch_attempt_id)`, columns as `attempts_by_correlation`, TTL 30 d, TWCS 1-day windows | "everything one job did". The `day` bucket stops one large job becoming one unbounded partition (same reason as `fetch_attempts_by_domain_day`) |
| `CREATE TABLE crawl_jobs` PK `(crawl_job_id)`: `kind text` (`seeds`/`search`/`api`), `source text`, `label text`, `started_at timestamp`, `finished_at timestamp` | registry for `GET /v1/jobs`; no TTL; **no secrets, no URLs lists, no parameters beyond the source name** |

Deliberately not added: job columns on page/media tables (reachable via the attempt), a job counter table, per-task job status (counts are derived by the API from `attempts_by_crawl_job`). Job *status* (running/finished) is not stored: `finished_at` is written only by a command that knows it finished; otherwise it stays NULL and the API reports "unknown", not "running".

**Required tests.** Frontier: admit with `job` → claim carries it; `fail`, `defer`, lease expiry and recovery keep it; duplicate admission with another job does not overwrite; legacy task without `job` → `None`. Seeds/search: one run = one id, a second run = a different id. Propagation: a child admitted from a job's event carries the parent's job and its own new `correlation_id`. Storage (isolated TLS node, NitKit reads back independently): attempts of two jobs are listed by `attempts_by_crawl_job` separately; one job's attempts share the id and differ in `correlation_id`; legacy rows read back `None`. Envelope: old bytes without the field still decode.

**Open questions.** (1) Envelope field vs metadata key (above). (2) *Resolved 2026-12-02 (developer decision): many-to-many association, section 10.* (3) Retention of `crawl_jobs` (proposed: none, rows are tiny).

## 10. Job-to-URL association (V015, Phase 5 decision: many-to-many; replaces first-job-wins as the permanent design)

**Decision and why.** A URL is an independently identified resource (`url_id` is derived from the canonical URL and never changes); a crawl job is one operator run. One URL can be met by many jobs and one job meets many URLs. With only the task-level
tag, a second job that re-found a known URL left no trace, so "what did job B see?" was unanswerable and a re-crawl campaign looked empty. The relationship is therefore stored as its own rows, not as a list inside a scalar field, and global
deduplication (one active task per URL) is kept strictly separate from the association.

**Tables (V015, additive, no TTL; NitKit owns the live schema, applied only with the owner's approval).**

| Table | Key | Purpose |
|---|---|---|
| `crawl_job_urls` | `((crawl_job_id, bucket), url_id)`, `bucket` = low 4 bits of `url_id` (16 partitions per job) | which URLs a job met; `first_associated_at` (written once), `last_associated_at`, job-specific `state`/`state_at`, `task_id`, `fetch_attempt_id`, `shared_with_job` |
| `crawl_jobs_by_url` | `((url_id), crawl_job_id)` | reverse index: which jobs met a URL, with the first-association time |

**Idempotency.** The forward row is created by `INSERT ... IF NOT EXISTS` (a lightweight transaction; the cost is one Paxos round per *new* association, accepted because associations are far fewer than fetches and need a stable first sighting).
A repeat sighting in the same job only moves `last_associated_at`. The reverse row is an upsert whose value is copied from the forward row, so retries and a half-failed earlier write converge. Canonical URL identity and discovery history are never written.

**Job-specific state** (independent per job): `queued` (this job owns an active task, or re-queued one), `joined` (another job's active task already covers the URL; `shared_with_job` names it), `skipped_recent` (inside the job's revisit window, deliberately not re-crawled),
`blocked`, `rejected_full`, `source_deferred`, and the attempt outcomes `retrying`, `succeeded`, `failed`. Admission-time states never overwrite what the job already learned, except `queued`, which records a genuine re-crawl inside the job. An outcome is written only
to the owner job's row; jobs that `joined` the task receive the same terminal outcome (`succeeded`/`failed`) with `shared_with_job` retained, so a reader can tell a shared outcome from an attempt the job ran itself.

**Re-crawl rules.**
1. Admission records the association for every job-tagged candidate whatever the decision, *after* the frontier answer. The outcome comes from the frontier reply (`admit` now also returns the existing task's owner job).
2. A finished task is deleted from Redis (ADR-016: no permanent "visited" record), so a later job that admits the same URL gets a **new task of its own**, tagged with that job, subject to the Scylla revisit window (`revisit_after_s`, per call; `0` forces a re-crawl campaign).
3. While a task is active, a second job does not create a duplicate task: it `joined`s the existing one. Repeated discovery inside one job creates no extra task and no extra association row.
4. Redis and Scylla are consistent by idempotence, not by a transaction: if the association write fails after the frontier admit, the admission handler is retried; the frontier answers `duplicate` and the association is written then. A lost outcome write (best effort, logged) loses only the job-level summary; the attempt rows keep `crawl_job_id`.

**Limits.** `jobs_for_url` and joined-state resolution read at most 200 jobs per URL. Listing a job's URLs reads the 16 buckets in order and is bounded by `limit`. Per-job counts are derived, not stored (no counter tables). A job that joined a task that is then dead-lettered is reported `failed` with `shared_with_job` set.
