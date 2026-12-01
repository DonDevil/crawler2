# Review candidates (V011) — Current Phase 5, work package 5B

> *Naming:* "Current Phase 5" is the Crawler and Scylla Production Readiness & Durable Knowledge
> milestone after the Phase 4 qualification. It is not the original roadmap's Control Center phase.

A **review candidate** is a *lead*: an external `nofollow` link that carries download evidence, produced by
strict-mode admission (`LinkAdmissionService._record_review_lead`). It is never queued, followed or charged,
its classification confidence is capped at **0.4**, and until V011 it lived only in logs and process memory.
V011 makes it durable. Additive migration only; V001–V010 are unchanged.

Persisted shape: `ReviewCandidate` in `crawler2/storage/scylla/review_candidates.py` (storage-owned; the
crawler maps its own lead onto it in `discovery/admission.py`).

## Access patterns → tables

| Pattern | Table | Partition | Clustering | Retention |
|---|---|---|---|---|
| R1 current state of a lead; list leads of an origin domain | `review_candidates` | `(origin_domain, shard)`, 16 shards of `sha256(candidate_id)` | `candidate_id` | indefinite |
| R2 sighting history of one lead | `review_candidate_sightings` | `candidate_id` | `seen_at DESC, sighting_id` | **180 days** (TTL, TWCS 7 d) |

* `candidate_id = uuid5(link_id)`. `link_id` is the crawler's stable, normalised `link_id_for(page, target)`,
  so any worker, any restart and any retry addresses the same row, and `get` needs only
  `(origin_domain, candidate_id)` because the shard is derived from `candidate_id`.
* Sharding stops one large site from becoming one unbounded partition. Listing a domain reads all 16 shards
  (`by_domain`, at most `scan_per_shard` = 2000 rows per shard, so exact below ~32 000 leads per domain).
  Changing the shard count moves rows and needs a migration.
* The state row has no expiry. Only the per-sighting detail ages out after 180 days; `first_seen`, `last_seen`
  and the latest provenance stay in R1.
* A **by-review-status queue is deliberately not built**: it needs a row move on every status change and has
  no consumer until an operator interface exists.

## Fields

State (R1): `link_id`, `candidate_url`, `origin_page_url`, `candidate_domain`, `link_kind`
(always `review_candidate`), `strict_mode` (`internal_strict` | `external_strict`),
`classification_confidence` (finite, in (0, 0.4]), `classification_reasons` (list of free-text strings,
1–16 entries, ≤ 200 chars each), `anchor_text` (truncated to 512 chars, not rejected), `source_url_id`
(derived from `origin_page_url`), `page_observation_id` and `page_version_id` (nullable references to the
existing page tables), `correlation_id`, `causation_id` (both nullable, kept distinct), `review_status`
(`new` initially), `first_seen`, `last_seen`.

There is no `crawl_job_id`: nothing in the discovery path carries one. The navigation reference is the plain
`link_id` string, not a foreign key, because review leads are never navigated and have no navigation row.

## Idempotency and ordering (no LWT)

`record(candidate, observed_at=…)` takes the discovering event's time, never "now". Every cell is written
with a timestamp derived from that fact (ADR-012 convergent cells):

| Cell | Write timestamp | Effect |
|---|---|---|
| everything except `first_seen` and `review_status` | `latest_wins(observed_at)` | the row always describes the latest sighting |
| `first_seen` | `earliest_wins(observed_at)` | a retry or late delivery can never move it later |
| `review_status = 'new'` | `1` | any later reviewer decision (real timestamp) wins; a re-crawl never resets it |
| sighting row | key `(candidate_id, seen_at, sighting_id)` | `sighting_id = uuid5(candidate_id, correlation_id or '', seen_at)` |

Timestamps are truncated to milliseconds before identity is computed, so identity and storage agree.
The four statements go in one logged batch (two partitions).

## Delivery guarantee and limits

* **At-least-once with idempotent writes.** No transactional outbox (deferred). A caller that gets
  `StorageUnavailableError` must keep the lead and retry; replaying is safe. `InvalidRecordError`
  (non-finite or > 0.4 confidence, malformed URL, empty identity, bad `strict_mode`, naive time) is permanent
  and raised before any write.
* If the process dies between discovery and a successful `record`, the lead is lost unless the page is
  re-crawled; there is no durable queue in front of storage.
* Consistency: writes at the authoritative level, `get`/`sightings` strong, `by_domain` eventual.
* The reviewer workflow (changing `review_status`) has no repository method yet; the convergence rules above
  are what it must build on.

## Verification

`tests/unit/storage/test_review_candidates_unit.py` (identity, shard spread, validation) and
`tests/integration/storage/test_review_candidates.py` against real Scylla: round trip of every field, replay
idempotency, out-of-order first/last-seen convergence, reviewer decision surviving a re-crawl, 40 leads
spread over shards and listed newest first, distinct correlations at one instant, 180-day TTL present, null
optional fields, anchor truncation, invalid records writing nothing, outage propagation. V011 is also covered
by the migration registry and the V010 → latest upgrade-path test.
