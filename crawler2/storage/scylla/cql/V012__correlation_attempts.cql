-- crawler2 keyspace, schema version 12: task-level correlation and attempt identity. Additive only; V001-V011 untouched.
--
-- Contract: docs/phases/current-phase-5-crawler-scylla-readiness/correlation-ids-audit.md (proposal §4, schema-owner review §8).
-- Nothing reads or writes the new columns until the crawler passes the values: every column is nullable and old rows stay null.
--
-- attempts_by_correlation (A1): "everything about this task". One partition per correlation id (the task lifecycle: every retry of one
-- task shares it), one row per fetch attempt, newest first. RETENTION: 30 days (default_time_to_live = 2592000 s), time-window compaction
-- with 1-day windows and gc_grace 10800, matching fetch_attempts_by_url / _by_domain_day. After 30 days a task is no longer reachable by
-- correlation; the authoritative fetch_attempts row (no TTL) stays and is still found by fetch_attempt_id. Approved by the user 2026-12-01.
--
-- Column additions: ALTER ... ADD IF NOT EXISTS is a syntax error on Scylla 6.2.3 and a repeated ADD fails with "conflicts with an
-- existing column", so each table gets ONE multi-column ALTER (atomic per statement) and Migrator tolerates exactly that conflict when
-- every named column already exists with the same type. fetch_attempts_by_* and the other navigation_*_v2 tables are deliberately NOT
-- changed: no read needs the correlation there (see review §8 item 2).

CREATE TABLE IF NOT EXISTS ${keyspace}.attempts_by_correlation (
    correlation_id uuid,
    started_at timestamp,
    fetch_attempt_id uuid,
    url_id uuid,
    domain_id uuid,
    attempt_number int,
    outcome text,
    finished_at timestamp,
    PRIMARY KEY ((correlation_id), started_at, fetch_attempt_id)
) WITH CLUSTERING ORDER BY (started_at DESC, fetch_attempt_id ASC)
  AND compaction = {'class': 'TimeWindowCompactionStrategy', 'compaction_window_unit': 'DAYS', 'compaction_window_size': 1}
  AND default_time_to_live = 2592000
  AND gc_grace_seconds = 10800;

ALTER TABLE ${keyspace}.fetch_attempts ADD (correlation_id uuid, attempt_number int);
ALTER TABLE ${keyspace}.navigation_by_link_v2 ADD (correlation_id uuid);
ALTER TABLE ${keyspace}.review_candidates ADD (attempt_id uuid, attempt_number int);
ALTER TABLE ${keyspace}.review_candidate_sightings ADD (attempt_id uuid, attempt_number int);
