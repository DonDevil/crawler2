-- crawler2 keyspace, schema version 10: navigation attempt identity. Additive only; V008/V009 untouched.
--
-- Problem: V008 keyed a traversal by (link_id, recorded_at, chain_id). `fetch_attempt_id` was only a
-- column, so two different attempts of one link/chain completing in the same millisecond overwrote
-- each other. A primary key cannot be changed with ALTER, so the four tables are re-created here with
-- `attempt_id` in the clustering key (V8-named tables stay as they are; they are no longer written).
--
-- attempt_id = fetch_attempt_id when the crawler supplies one, otherwise a deterministic UUIDv5 of the
-- record's own content (never random): the same record replayed always maps to the same row.
-- The repository writes only these *_v2 tables and reads both generations (legacy rows have attempt_id NULL
-- in the result). Once the legacy tables are verified empty a later, separately reviewed migration may retire them.
-- chain_id is a plain column here (empty string is valid); it no longer takes part in the key.

CREATE TABLE IF NOT EXISTS ${keyspace}.navigation_by_link_v2 (
    link_id text,
    recorded_at timestamp,
    attempt_id uuid,
    chain_id text,
    origin_domain text,
    origin_page_url text,
    link_url text,
    link_class text,
    mode text,
    max_external_hops int,
    external_hops_consumed int,
    last_fetched_url text,
    final_status text,
    status text,
    stop_reason text,
    blocked_source_url text,
    blocked_url text,
    blocked_domain text,
    blocked_verdict text,
    pending_url text,
    steps_json text,
    fetch_attempt_id uuid,
    started_at timestamp,
    finished_at timestamp,
    surface text,
    link_kind text,
    classification_confidence double,
    strict_mode text,
    resume_url text,
    charged_url text,
    PRIMARY KEY ((link_id), recorded_at, attempt_id)
) WITH CLUSTERING ORDER BY (recorded_at DESC, attempt_id ASC)
  AND compaction = {'class': 'SizeTieredCompactionStrategy'};

CREATE TABLE IF NOT EXISTS ${keyspace}.navigation_by_source_page_v2 (
    source_url_id uuid,
    month int,
    recorded_at timestamp,
    link_id text,
    attempt_id uuid,
    chain_id text,
    origin_domain text,
    link_url text,
    link_class text,
    final_status text,
    status text,
    surface text,
    stop_reason text,
    last_fetched_url text,
    external_hops_consumed int,
    PRIMARY KEY ((source_url_id, month), recorded_at, link_id, attempt_id)
) WITH CLUSTERING ORDER BY (recorded_at DESC, link_id ASC, attempt_id ASC)
  AND compaction = {'class': 'SizeTieredCompactionStrategy'};

CREATE TABLE IF NOT EXISTS ${keyspace}.navigation_by_domain_v2 (
    origin_domain text,
    month int,
    shard int,
    recorded_at timestamp,
    link_id text,
    attempt_id uuid,
    chain_id text,
    origin_page_url text,
    link_url text,
    link_class text,
    final_status text,
    status text,
    surface text,
    stop_reason text,
    last_fetched_url text,
    external_hops_consumed int,
    PRIMARY KEY ((origin_domain, month, shard), recorded_at, link_id, attempt_id)
) WITH CLUSTERING ORDER BY (recorded_at DESC, link_id ASC, attempt_id ASC)
  AND compaction = {'class': 'SizeTieredCompactionStrategy'};

CREATE TABLE IF NOT EXISTS ${keyspace}.navigation_blocked_by_domain_v2 (
    origin_domain text,
    month int,
    shard int,
    recorded_at timestamp,
    link_id text,
    attempt_id uuid,
    chain_id text,
    origin_page_url text,
    blocked_source_url text,
    blocked_url text,
    blocked_domain text,
    blocked_verdict text,
    stop_reason text,
    status text,
    surface text,
    PRIMARY KEY ((origin_domain, month, shard), recorded_at, link_id, attempt_id)
) WITH CLUSTERING ORDER BY (recorded_at DESC, link_id ASC, attempt_id ASC)
  AND compaction = {'class': 'TimeWindowCompactionStrategy', 'compaction_window_unit': 'DAYS', 'compaction_window_size': 7}
  AND default_time_to_live = 7776000
  AND gc_grace_seconds = 10800;
