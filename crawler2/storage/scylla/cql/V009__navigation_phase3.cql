-- crawler2 keyspace, schema version 9: Phase 3 NavigationRecord fields. Additive only; V008 untouched.
-- Exact TraversalStatus (success | budget_exhausted | policy_blocked | fetch_failed | timeout |
-- redirect_loop | ssrf_blocked) is persisted as `status`; `final_status` stays the coarse derived
-- value (completed | blocked | failed | stopped) that V008 readers already use.
-- Rows written before V009 have NULL in every new column (readers must treat NULL as "unknown").

-- N1 (canonical record): everything the crawler produces that the V008 columns did not hold.
ALTER TABLE ${keyspace}.navigation_by_link ADD (
    status text,
    started_at timestamp,
    finished_at timestamp,
    surface text,
    link_kind text,
    classification_confidence double,
    strict_mode text,
    resume_url text,
    charged_url text
);

-- N2/N3 (summaries): the exact status and surface, so lists can show/filter on them client-side.
ALTER TABLE ${keyspace}.navigation_by_source_page ADD (status text, surface text);
ALTER TABLE ${keyspace}.navigation_by_domain ADD (status text, surface text);

-- N4 (blocked list): exact status distinguishes policy_blocked / budget_exhausted / ssrf_blocked.
ALTER TABLE ${keyspace}.navigation_blocked_by_domain ADD (status text, surface text);
