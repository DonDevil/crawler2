-- crawler2 keyspace, schema version 14: crawl_job_id, the operator-run grouping above task and attempt. Additive only; V001-V013 untouched.
--
-- Contract: docs/phases/current-phase-5-crawler-scylla-readiness/correlation-ids-audit.md section 9. A crawl job is ONE operator-initiated run
-- that admits URLs (a seeds run, a search run, a future API-started run). It groups tasks: crawl_job_id > task_id/correlation_id > attempt_id.
-- Minted once at the origin command; children inherit; the first admitting job owns the TASK (V015 adds the many-to-many job-to-URL association); absent = NULL (never invented). Every new column is
-- nullable and old rows stay null; nothing reads or writes them until the crawler passes the value.
--
-- attempts_by_crawl_job: "everything one job did", one row per fetch attempt. The (crawl_job_id, day) partition bounds a large job to one UTC
-- day per partition (same reason as fetch_attempts_by_domain_day). RETENTION: 30 days (default_time_to_live = 2592000 s), 1-day TWCS windows,
-- gc_grace 10800, matching attempts_by_correlation. After 30 days the detail is gone; the authoritative fetch_attempts row (no TTL) keeps the
-- crawl_job_id column and stays found by fetch_attempt_id. Reading a whole job = iterate days between crawl_jobs.started_at and finished_at.
--
-- crawl_jobs: registry, one small row per job. No TTL. Holds NO secrets, NO URL lists and NO run parameters beyond the source name.
-- finished_at is written only by a command that knows it finished; NULL means "unknown", never "running".
--
-- Column additions: one multi-column ALTER per table (ALTER ... ADD IF NOT EXISTS is a syntax error on Scylla 6.2.3), as in V012.

CREATE TABLE IF NOT EXISTS ${keyspace}.attempts_by_crawl_job (
    crawl_job_id uuid,
    day int,
    started_at timestamp,
    fetch_attempt_id uuid,
    url_id uuid,
    domain_id uuid,
    correlation_id uuid,
    attempt_number int,
    outcome text,
    finished_at timestamp,
    PRIMARY KEY ((crawl_job_id, day), started_at, fetch_attempt_id)
) WITH CLUSTERING ORDER BY (started_at DESC, fetch_attempt_id ASC)
  AND compaction = {'class': 'TimeWindowCompactionStrategy', 'compaction_window_unit': 'DAYS', 'compaction_window_size': 1}
  AND default_time_to_live = 2592000
  AND gc_grace_seconds = 10800;

CREATE TABLE IF NOT EXISTS ${keyspace}.crawl_jobs (
    crawl_job_id uuid PRIMARY KEY,
    kind text,
    source text,
    label text,
    started_at timestamp,
    finished_at timestamp
);

ALTER TABLE ${keyspace}.fetch_attempts ADD (crawl_job_id uuid);
ALTER TABLE ${keyspace}.review_candidates ADD (crawl_job_id uuid);
ALTER TABLE ${keyspace}.review_candidate_sightings ADD (crawl_job_id uuid);
ALTER TABLE ${keyspace}.navigation_by_link_v2 ADD (crawl_job_id uuid);
