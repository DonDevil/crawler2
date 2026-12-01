-- crawler2 keyspace, schema version 11: durable review candidates. Additive only; V001-V010 untouched.
--
-- A review candidate is a *lead*, never a confirmed candidate: an external `nofollow` link that carries
-- download evidence, recorded by strict-mode admission (classification confidence is capped at 0.4).
-- It is never queued, followed or charged, so it has no navigation row; until this migration it existed
-- only in logs and process memory.
--
-- candidate_id = uuid5(link_id): the crawler's `link_id_for(page, target)` is already stable and
-- normalised, so a replay (same lead, any worker, any restart) addresses the same row.
--
-- review_candidates (R1) holds the current state of one lead. Partition (origin_domain, shard): a whole site's
-- leads must not become one unbounded partition, so they are spread over REVIEW_CANDIDATE_SHARDS (=16) by
-- hash(candidate_id); shard comes from the candidate_id alone, so a read-by-id needs no scan. Listing a domain
-- queries all 16 shards. Changing the shard count moves rows and therefore needs a migration, not an edit.
--
-- Write timestamps are the fact's time, not arrival time (ADR-012 convergent cells, no LWT):
--   * every column except first_seen and review_status is written with latest_wins(seen_at), so the row
--     always describes the *latest* sighting and an out-of-order or duplicated delivery converges;
--   * first_seen is written with earliest_wins(seen_at), so a retry can never move it later;
--   * review_status is initialised to 'new' at write timestamp 1, so any later reviewer decision (real
--     timestamp) wins and a re-crawl never resets it.
--
-- review_candidate_sightings (R2) is the append-only history (one row per sighting). RETENTION: 180 days
-- (default_time_to_live = 15552000 s; append-only history, so time-window compaction like V010's blocked
-- table). The state row in R1 keeps first_seen/last_seen/latest provenance without
-- expiry; only per-sighting detail ages out. sighting_id = uuid5(candidate_id, correlation_id or '', seen_at),
-- so a retried sighting rewrites the same row.
--
-- Not included (deferred until an operator interface needs it): a by-review-status queue. It needs a row move on
-- every status change and has no consumer yet. navigation references are plain link_id strings, not foreign keys.

CREATE TABLE IF NOT EXISTS ${keyspace}.review_candidates (
    origin_domain text,
    shard int,
    candidate_id uuid,
    link_id text,
    candidate_url text,
    origin_page_url text,
    candidate_domain text,
    link_kind text,
    strict_mode text,
    classification_confidence double,
    classification_reasons frozen<list<text>>,
    anchor_text text,
    source_url_id uuid,
    page_observation_id uuid,
    page_version_id uuid,
    correlation_id text,
    causation_id text,
    review_status text,
    first_seen timestamp,
    last_seen timestamp,
    PRIMARY KEY ((origin_domain, shard), candidate_id)
) WITH compaction = {'class': 'SizeTieredCompactionStrategy'};

CREATE TABLE IF NOT EXISTS ${keyspace}.review_candidate_sightings (
    candidate_id uuid,
    seen_at timestamp,
    sighting_id uuid,
    origin_domain text,
    link_id text,
    strict_mode text,
    classification_confidence double,
    classification_reasons frozen<list<text>>,
    source_url_id uuid,
    page_observation_id uuid,
    page_version_id uuid,
    correlation_id text,
    causation_id text,
    PRIMARY KEY ((candidate_id), seen_at, sighting_id)
) WITH CLUSTERING ORDER BY (seen_at DESC, sighting_id ASC)
  AND compaction = {'class': 'TimeWindowCompactionStrategy', 'compaction_window_unit': 'DAYS', 'compaction_window_size': 7}
  AND default_time_to_live = 15552000
  AND gc_grace_seconds = 10800;
