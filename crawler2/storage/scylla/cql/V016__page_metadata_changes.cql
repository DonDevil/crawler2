-- crawler2 keyspace, schema version 16: page metadata change records (title-only edits). Additive only; V001-V015 untouched.
--
-- Decision (Phase 5, developer-approved): a title-only edit is NOT a content revision. The revision id is decided by the normalized
-- body text plus the media set (<head> is excluded), so a title edit re-sights the same revision. What changed is recorded here instead,
-- linked to the page identity (url_id) and to the content revision that was current when the new value was observed.
--
-- page_metadata_current: the last observed value per (URL, field), the baseline the next observation is compared with. A value of NULL
-- means "observed, absent". A missing row means "never observed". Only an observation newer than observed_at replaces it, by a
-- conditional write (IF observation_id = <the one read>), so concurrent observers cannot overwrite each other or move the baseline back.
-- previous_value / previous_observation_id keep the value this baseline replaced, so a replay of the observation that set it can rewrite
-- its change row (the row write follows the baseline write; a crash between the two is repaired by the redelivered event).
CREATE TABLE IF NOT EXISTS ${keyspace}.page_metadata_current (
    url_id uuid,
    field text,
    value text,
    observed_at timestamp,
    observation_id uuid,
    page_version_id uuid,
    revision_id uuid,
    previous_value text,
    previous_observation_id uuid,
    PRIMARY KEY ((url_id), field)
);

-- page_metadata_changes: immutable history, one row per observed change of a field. Partition (url_id, field) holds the whole history
-- of one field of one page (bounded by real edits), newest first. The clustering key includes observation_id, so replaying the same
-- observation rewrites the same row (idempotent); the same old->new transition seen again in a later observation is a new fact.
-- old_value NULL: the field was absent before. Historical rows are never updated or deleted by the crawler.
CREATE TABLE IF NOT EXISTS ${keyspace}.page_metadata_changes (
    url_id uuid,
    field text,
    observed_at timestamp,
    observation_id uuid,
    old_value text,
    new_value text,
    revision_id uuid,
    page_version_id uuid,
    previous_observation_id uuid,
    extractor text,
    normalization text,
    PRIMARY KEY ((url_id, field), observed_at, observation_id)
) WITH CLUSTERING ORDER BY (observed_at DESC, observation_id ASC);
