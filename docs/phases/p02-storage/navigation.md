# Navigation records (V008)

Source contract: `crawler2/crawlers/policy.py` (`NavigationRecord`, `Provenance`, `NavStep`). No new
model is introduced; `ScyllaNavigationRepository.record(record, recorded_at=…)` consumes it.
The persisted field set is exactly what the dataclasses carry (link_id, chain_id, origin domain/page,
link url/class, mode, hop budget and consumption, steps, blocked source/destination/verdict, stop reason,
pending url) plus a derived `final_status` (`completed | blocked | failed | stopped`) and an optional
`fetch_attempt_id`. If the crawler-side workstream renames fields, change `navigation.py` only.

## Access patterns → tables

| Pattern | Table | Partition | Clustering | Rows/partition | Retention |
|---|---|---|---|---|---|
| N1 traversal(s) by `link_id`, redirect chain (`steps_json`), final status | `navigation_by_link` | `link_id` | `recorded_at DESC, chain_id` | = retries of one link (single digits) | indefinite |
| N2 traversals from a source page | `navigation_by_source_page` | `(source_url_id, month)` | `recorded_at DESC, link_id, chain_id` | links on one page × retries per month (≤ ~10⁴) | indefinite |
| N3 traversals of a domain | `navigation_by_domain` | `(origin_domain, month, shard)`, 16 shards of `sha256(link_id)` | same | month volume / 16 (1 M → ~62 k) | indefinite |
| N4 blocked transitions of a domain | `navigation_blocked_by_domain` | same as N3 | same | blocked share of N3 | **90 days** (TTL, TWCS 7 d) |

Why: `link_id` is the stable identity (owns the external-hop budget), so N1 is the authority and the
other three are copies written in the same logged batch (≤ 4 rows, 4 partitions — deliberately small).
A hot domain cannot create an unbounded partition because both the month and the shard bound it.
No secondary index, no materialized view, no `ALLOW FILTERING`; N4 exists as a table because "blocked
only" is a first-class query and filtering N3 would scan every shard.

Idempotency: primary key `(link_id, recorded_at, chain_id)`; the caller supplies `recorded_at`
(completion time), never "now" inside the repository, so a replay rewrites identical rows. A retried
link adds one row per attempt to the same N1 partition; `latest()` reads `LIMIT 1`.

Reads: `by_link`, `latest` (LOCAL_QUORUM), `for_source_page`, `for_domain(blocked_only=…)`
(LOCAL_ONE; domain reads fan out 16 shards per month and merge). A non-URL `origin_page_url`
raises `InvalidUrlError` rather than being stored half-indexed.

Measured (isolated TLS+auth node, one connection, loopback, 300 records): write p50 0.5 ms / p99 1.4 ms;
`by_link` read p50 0.5 ms / p99 1.3 ms; 16-shard domain read 6.3 ms. Indicative only.

Stable identities used elsewhere are unchanged: page = `UrlId` of the canonical URL, domain = canonical
host, page version = `UrlId + body digest`; media links live in V005 (`media*` tables), not here.

## V009 — Phase 3 fields (additive; V008 untouched)

Execution host of every test: NitKit (Scylla-side); live dev node via Docker network, isolated keyspaces.

| Phase 3 field (`NavigationRecord` / `Provenance`) | Stored in | Column | Representation |
|---|---|---|---|
| `status` (`TraversalStatus`, 7 values) | N1, N2, N3, N4 | `status` | exact enum value; **never collapsed** |
| (derived) coarse bucket | N1–N4 | `final_status` | `completed/blocked/failed/stopped`, derived from `status` (success→completed; policy_blocked, budget_exhausted→blocked; fetch_failed, timeout→failed; redirect_loop, redirect_limit, ssrf_blocked→stopped) |
| `started_at`, `finished_at` (ISO-8601 strings) | N1 | `started_at`, `finished_at` | `timestamp` (UTC instant, ms precision). `""`→NULL; naive time → `InvalidRecordError` |
| `recorded_at` (caller argument) | key of N1–N4 | `recorded_at` | must be tz-aware; the crawler passes the parsed `finished_at` |
| `surface` | N1, N2, N3, N4 | `surface` | `http`/`browser` |
| step `at` | N1 | inside `steps_json` | ISO string preserved verbatim, with all other step fields |
| `link_kind`, `classification_confidence`, `strict_mode`, `resume_url`, `charged_url` | N1 only | same names | text / double |
| `max_external_hops`, `mode`, `pending_url`, blocked fields, `link_class`, `chain_id` | N1 (as in V008) | unchanged | unchanged |

Rows written under V008 read back with NULL in the new columns (`status is None` = "written before V009").

Validation (before any write, `InvalidRecordError`): empty `link_id`, `origin_domain` or `origin_page_url`;
naive `recorded_at`/`started_at`/`finished_at`; a non-URL page. An empty `chain_id` is **valid** (it is a
clustering column; non-candidate provenance uses it).

Identity/idempotency: superseded by V010 below (V008/V009 tables keyed `(link_id, recorded_at, chain_id)`).

Contract gap found (crawler-side): `NavigationRecord.to_dict()` omits `provenance.charged_url` and
`resume_url`. The repository reads the dataclass directly and stores both; consumers of `to_dict()` do not see them.

## V010 — attempt identity (additive; V008/V009 untouched)

**Problem fixed.** In V008/V009 the key was `(link_id, recorded_at, chain_id)`; `fetch_attempt_id` was only a column, so two different
attempts of one link/chain completing in the same millisecond overwrote each other. A Scylla primary key cannot be altered, hence V010
creates `navigation_by_link_v2`, `navigation_by_source_page_v2`, `navigation_by_domain_v2`, `navigation_blocked_by_domain_v2` with the same
partition keys and ordering as N1–N4 and `attempt_id uuid` as the final clustering column:

| Table | Partition | Clustering (newest first) |
|---|---|---|
| `navigation_by_link_v2` (N1, canonical, all fields) | `link_id` | `recorded_at DESC, attempt_id` |
| `navigation_by_source_page_v2` (N2) | `(source_url_id, month)` | `recorded_at DESC, link_id, attempt_id` |
| `navigation_by_domain_v2` (N3) | `(origin_domain, month, shard)` | `recorded_at DESC, link_id, attempt_id` |
| `navigation_blocked_by_domain_v2` (N4, TTL 90 d) | `(origin_domain, month, shard)` | `recorded_at DESC, link_id, attempt_id` |

`chain_id` is now a plain column (empty string valid) and no longer part of the key. Partition sizes are unchanged from N1–N4
(partition keys identical; `attempt_id` only adds rows for genuinely distinct attempts).

**`attempt_id`** = the crawler's `fetch_attempt_id` when supplied; otherwise a **deterministic UUIDv5** of
`link_id, chain_id, recorded_at(ms), started_at, finished_at, status, pending_url, steps_json`. Never random: replaying the same
record (same `recorded_at`) rewrites the same rows; two different records or attempts, even within one millisecond, are different rows.
Production writes should always pass `fetch_attempt_id`; the derived id exists so a missing id can never cause an overwrite or a duplicate.
Replaying an attempt with a *different* `recorded_at` is a different row — the caller must keep the original completion time.

**Migration sequence / existing data.** V008 → V009 → V010, all additive; nothing is dropped or copied. The repository **writes only the `_v2`
tables** and **reads both generations** (legacy rows have `attempt_id = None`, and `status = None` if they predate V009).
Retiring the legacy tables is a separate, reviewed future migration after they are verified empty. None of V008–V010 has been
applied to the live `crawler2` keyspace (operator runs `crawler2-storage migrate`; until then `ScyllaStorage.open` refuses the older schema).

`finished_at` is optional in the repository (NULL = unknown): the key depends on `recorded_at`, which is mandatory and tz-aware;
`finished_at` is stored when present, and must carry a timezone.

Why N1-only for provenance fields: they are read when one traversal is inspected (by link / attempt), not used to select or order lists;
the list tables (N2–N4) carry only what a list row needs (`status`, `surface`, coarse status, urls, hops).

## Phase 4 qualification (2026-11-29, execution host NitKit, Scylla-side)

Scope: code correctness and local integration against the live dev node's **isolated test keyspaces** only (`crawler2_nav_*`, created and dropped by
the tests). No migration was applied to the live `crawler2` keyspace. Not a production or cross-machine qualification.

**Defects found and fixed in `ScyllaNavigationRepository`**

1. *Wrong exception class for permanent record defects.* An unknown `status` raised a bare `ValueError` and a malformed `origin_page_url` raised
   `InvalidUrlError` (also a `ValueError`), neither a `StorageError`. `validate()` now converts both, and a non-finite `classification_confidence`,
   to `InvalidRecordError` **before any write**, so the crawler recorder's `except InvalidRecordError` drop-and-log path applies and nothing else
   is swallowed. `StorageUnavailableError` (driver outage) is untouched and still propagates as retryable.
2. *Non-deterministic order among rows sharing a millisecond.* Merged reads sorted on `recorded_at` (or `recorded_at, link_id`) only, while the
   per-partition `LIMIT` returns rows in clustering order (`link_id, attempt_id` ASC). With ties, page 1 could disagree with the head of the full
   list. Reads now order `recorded_at DESC, link_id ASC, attempt_id ASC` (same as the tables), so limits and pagination are consistent.

**Audit results (no change needed)**

* V001–V008 files are unchanged since their introduction; V009 is `ALTER … ADD` only; V010 is `CREATE TABLE IF NOT EXISTS` only.
* V2 primary keys all end in `attempt_id`; `INSERT`s target only `_v2` tables; reads query the `_v2` and legacy tables and concatenate.
* Fallback `attempt_id` (UUIDv5) is stable: namespace constant, `recorded_at` normalised to UTC milliseconds, `steps_json` serialised with
  `sort_keys=True`, `None` rendered as `""`, so dictionary key order and timezone spelling do not change it (unit-tested, no DB).
* A record present in both a legacy and a `_v2` table (not produced by any code path: legacy tables are no longer written) would be returned twice
  by `by_link`; legacy rows have `attempt_id = None`, so they can be told apart. Not de-duplicated by design.
* `chain_id = ""` is valid (plain column). `finished_at` empty → NULL; it is not required by the repository (documented above).
* There is **no `by_attempt` accessor**: an attempt is reached through `by_link(link_id)` and matched on `attempt_id`/`fetch_attempt_id`.

**Tests (real Scylla, isolated keyspaces; env `RUN_INTEGRATION_TESTS=1`, contact point `172.18.0.4`)**

* `tests/integration/storage/test_navigation.py` + `test_schema.py` + `tests/unit/storage`: **87 passed, 0 failed, 0 skipped**.
  New: all seven `TraversalStatus` values round-trip through by-link, by-domain, blocked, by-source-page (exact `status` preserved; coarse
  `final_status` derived from it; the blocked list N4 carries exact status only); invalid status / URL / NaN confidence → `InvalidRecordError`
  with zero rows written; deterministic same-millisecond ordering and paging; fallback identity stability (`test_navigation_identity.py`).
  Existing: V008→V009→V010 upgrade with a legacy row, same-millisecond distinct attempts, idempotent replay, naive timestamps refused,
  store outage raised.
* Full repository suite, run from this host shell: `30 failed, 1343 passed, 33 skipped, 107 errors` in 529 s. Every failure/error seen is
  environmental: `redis:6379` does not resolve outside the Docker network (123 occurrences), MinIO credentials are not configured (15), one test needs
  `CRAWLER2_HOST_ID`. None is in navigation/storage code; this is **not** a clean full-suite result and should be re-run inside the compose network.
  Browser tests were skipped (`RUN_BROWSER_TESTS` unset; Crawler-side scope).
