-- crawler2 keyspace, schema version 8: durable NavigationRecord (strict-navigation traversals).
-- Source contract: crawler2/crawlers/policy.py (NavigationRecord, Provenance). Design and
-- partition sizing: docs/phases/p02-storage/navigation.md. Additive only.
--
-- A traversal is identified by Provenance.link_id (stable across redirects and retries).
-- Retries of one link append rows to the same partition, so a link partition is bounded by the
-- retry budget (single digits), not by crawl size.

-- N1: traversals by link_id (newest first). Authoritative. Retained.
CREATE TABLE IF NOT EXISTS ${keyspace}.navigation_by_link (
    link_id text,
    recorded_at timestamp,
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
    stop_reason text,
    blocked_source_url text,
    blocked_url text,
    blocked_domain text,
    blocked_verdict text,
    pending_url text,
    steps_json text,
    fetch_attempt_id uuid,
    PRIMARY KEY ((link_id), recorded_at, chain_id)
) WITH CLUSTERING ORDER BY (recorded_at DESC, chain_id ASC)
  AND compaction = {'class': 'SizeTieredCompactionStrategy'};

-- N2: traversals that started from a source page, per UTC month. Authoritative copy of N1.
CREATE TABLE IF NOT EXISTS ${keyspace}.navigation_by_source_page (
    source_url_id uuid,
    month int,
    recorded_at timestamp,
    link_id text,
    chain_id text,
    origin_domain text,
    link_url text,
    link_class text,
    final_status text,
    stop_reason text,
    last_fetched_url text,
    external_hops_consumed int,
    PRIMARY KEY ((source_url_id, month), recorded_at, link_id, chain_id)
) WITH CLUSTERING ORDER BY (recorded_at DESC, link_id ASC, chain_id ASC)
  AND compaction = {'class': 'SizeTieredCompactionStrategy'};

-- N3: traversals of an originating domain, per UTC month and 16 shards (hash of link_id).
CREATE TABLE IF NOT EXISTS ${keyspace}.navigation_by_domain (
    origin_domain text,
    month int,
    shard int,
    recorded_at timestamp,
    link_id text,
    chain_id text,
    origin_page_url text,
    link_url text,
    link_class text,
    final_status text,
    stop_reason text,
    last_fetched_url text,
    external_hops_consumed int,
    PRIMARY KEY ((origin_domain, month, shard), recorded_at, link_id, chain_id)
) WITH CLUSTERING ORDER BY (recorded_at DESC, link_id ASC, chain_id ASC)
  AND compaction = {'class': 'SizeTieredCompactionStrategy'};

-- N4: blocked transitions of an originating domain (diagnostic, 90-day TTL). Derived from N1.
CREATE TABLE IF NOT EXISTS ${keyspace}.navigation_blocked_by_domain (
    origin_domain text,
    month int,
    shard int,
    recorded_at timestamp,
    link_id text,
    chain_id text,
    origin_page_url text,
    blocked_source_url text,
    blocked_url text,
    blocked_domain text,
    blocked_verdict text,
    stop_reason text,
    PRIMARY KEY ((origin_domain, month, shard), recorded_at, link_id, chain_id)
) WITH CLUSTERING ORDER BY (recorded_at DESC, link_id ASC, chain_id ASC)
  AND compaction = {'class': 'TimeWindowCompactionStrategy', 'compaction_window_unit': 'DAYS', 'compaction_window_size': 7}
  AND default_time_to_live = 7776000
  AND gc_grace_seconds = 10800;
