# Navigation records (V008)

Source contract: `crawler2/crawlers/policy.py` (`NavigationRecord`, `Provenance`, `NavStep`). No new
model is introduced; `ScyllaNavigationRepository.record(record, recorded_at=…)` consumes it.
The persisted field set is exactly what the dataclasses carry (link_id, chain_id, origin domain/page,
link url/class, mode, hop budget and consumption, steps, blocked source/destination/verdict, stop reason,
pending url) plus a derived `final_status` (`completed | blocked | failed | stopped`) and an optional
`fetch_attempt_id`. If the crawler-side workstream renames fields, change `navigation.py` only.

## Access patterns → tables

| Pattern | Table | Partition | Clustering | Rows/partition | Retention |
|---|---|---|---|---|---|
| N1 traversal(s) by `link_id`, redirect chain (`steps_json`), final status | `navigation_by_link` | `link_id` | `recorded_at DESC, chain_id` | = retries of one link (single digits) | indefinite |
| N2 traversals from a source page | `navigation_by_source_page` | `(source_url_id, month)` | `recorded_at DESC, link_id, chain_id` | links on one page × retries per month (≤ ~10⁴) | indefinite |
| N3 traversals of a domain | `navigation_by_domain` | `(origin_domain, month, shard)`, 16 shards of `sha256(link_id)` | same | month volume / 16 (1 M → ~62 k) | indefinite |
| N4 blocked transitions of a domain | `navigation_blocked_by_domain` | same as N3 | same | blocked share of N3 | **90 days** (TTL, TWCS 7 d) |

Why: `link_id` is the stable identity (owns the external-hop budget), so N1 is the authority and the
other three are copies written in the same logged batch (≤ 4 rows, 4 partitions — deliberately small).
A hot domain cannot create an unbounded partition because both the month and the shard bound it.
No secondary index, no materialized view, no `ALLOW FILTERING`; N4 exists as a table because "blocked
only" is a first-class query and filtering N3 would scan every shard.

Idempotency: primary key `(link_id, recorded_at, chain_id)`; the caller supplies `recorded_at`
(completion time), never "now" inside the repository, so a replay rewrites identical rows. A retried
link adds one row per attempt to the same N1 partition; `latest()` reads `LIMIT 1`.

Reads: `by_link`, `latest` (LOCAL_QUORUM), `for_source_page`, `for_domain(blocked_only=…)`
(LOCAL_ONE; domain reads fan out 16 shards per month and merge). A non-URL `origin_page_url`
raises `InvalidUrlError` rather than being stored half-indexed.

Measured (isolated TLS+auth node, one connection, loopback, 300 records): write p50 0.5 ms / p99 1.4 ms;
`by_link` read p50 0.5 ms / p99 1.3 ms; 16-shard domain read 6.3 ms. Indicative only.

Stable identities used elsewhere are unchanged: page = `UrlId` of the canonical URL, domain = canonical
host, page version = `UrlId + body digest`; media links live in V005 (`media*` tables), not here.
