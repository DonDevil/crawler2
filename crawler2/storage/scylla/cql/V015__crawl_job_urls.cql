-- crawler2 keyspace, schema version 15: many-to-many association between crawl jobs and URLs. Additive only; V001-V014 untouched.
--
-- Decision (Phase 5, developer-approved): a URL is an independently identified resource; a crawl job is one operator run. One URL can
-- take part in many jobs and one job in many URLs. The frontier task still has a single owner job (the job that created the task);
-- these tables are the durable truth about which jobs a URL belongs to and how each job fared. docs/architecture/frontier.md,
-- docs/phases/current-phase-5-crawler-scylla-readiness/correlation-ids-audit.md section 9.
--
-- crawl_job_urls: "which URLs did job J touch, and how did each fare". PRIMARY KEY ((crawl_job_id, bucket), url_id). bucket = low 4 bits of
-- the url_id (0..15): bounds one partition to 1/16 of a job and lets a reader fan out over 16 partitions. One row per (job, URL), written
-- idempotently: first_associated_at is set once by a lightweight transaction (IF NOT EXISTS) and never changes; repeated discovery of the
-- same URL in the same job only moves last_associated_at. state is the JOB-SPECIFIC processing state, independent of any other job:
--   queued | joined | skipped_recent | blocked | rejected_full | source_deferred | retrying | succeeded | failed
-- shared_with_job: for 'joined', the job whose active task this job rides on; for a state resolved from that task it is kept so a reader
-- can tell a shared outcome from an own attempt. No TTL: this is the durable job-to-URL record. No secrets; the URL text is stored once.
--
-- crawl_jobs_by_url: the reverse index, "which jobs touched URL U". PRIMARY KEY ((url_id), crawl_job_id). Plain upsert; associated_at is
-- always copied from crawl_job_urls.first_associated_at, so repeating the write changes nothing.

CREATE TABLE IF NOT EXISTS ${keyspace}.crawl_job_urls (
    crawl_job_id uuid,
    bucket tinyint,
    url_id uuid,
    url text,
    domain_id uuid,
    first_associated_at timestamp,
    last_associated_at timestamp,
    state text,
    state_at timestamp,
    task_id text,
    fetch_attempt_id uuid,
    shared_with_job uuid,
    PRIMARY KEY ((crawl_job_id, bucket), url_id)
);

CREATE TABLE IF NOT EXISTS ${keyspace}.crawl_jobs_by_url (
    url_id uuid,
    crawl_job_id uuid,
    associated_at timestamp,
    PRIMARY KEY ((url_id), crawl_job_id)
);
