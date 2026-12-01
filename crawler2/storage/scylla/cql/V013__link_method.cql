-- crawler2 keyspace, schema version 13: HTTP method of a discovered link. Additive only; V001-V012 untouched.
--
-- links_by_page_version.method: the method a form_action link would use (POST), null for every other link and for every row
-- written before V013 (old rows read back method=None). One ALTER statement; a re-run after a partial apply is tolerated by
-- Migrator only when the column already exists with the same type (see V012).
-- Requested by the crawler side (DiscoveredLink.method); forms are recorded, never submitted. Approved by the user 2026-12-02.

ALTER TABLE ${keyspace}.links_by_page_version ADD (method text);
