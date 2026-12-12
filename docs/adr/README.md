# Architecture Decision Records

| ADR | Title | Status |
|---|---|---|
| [001](ADR-001-repository-layout.md) | Repository layout and logical boundaries | Accepted |
| [002](ADR-002-scylladb-durable-store.md) | ScyllaDB as the durable store | Accepted |
| [003](ADR-003-object-storage.md) | S3-compatible object storage (MinIO) | Accepted |
| [004](ADR-004-redis-streams-events.md) | Redis Streams as event transport, with an outbox | Accepted |
| [005](ADR-005-legal-compliance.md) | Legal / compliance posture | **Open** |
| [006](ADR-006-multi-host-topology.md) | Multi-host topology, host identity and time | Accepted |
| [007](ADR-007-contract-package.md) | Versioned cross-repository contract package | Accepted (amended by 010) |
| [008](ADR-008-identity-scheme.md) | Identity scheme: typed, prefixed UUIDs; derived vs allocated | Accepted |
| [009](ADR-009-event-envelope-and-evolution.md) | Event envelope, ownership catalog and contract evolution | Accepted |
| [010](ADR-010-contract-package-scope.md) | Contract package scope and schema source of truth | Accepted |
| [011](ADR-011-fingerprinter-boundary.md) | crawler2 ↔ fingerprinter boundary and data ownership | Accepted |
| [012](ADR-012-scylla-storage-model.md) | Scylla storage model: query tables, convergent writes, bounded partitions | Accepted |
| [013](ADR-013-outbox-and-event-delivery.md) | Outbox, relay and consumer idempotency | Accepted |
| [014](ADR-014-object-store-layout.md) | Object-store key layout and integrity | Accepted |
| [015](ADR-015-frontier-execution-model.md) | Frontier execution model: execution queues, shared domain gate, eligible-domain index | Accepted |
| [016](ADR-016-frontier-task-lifecycle.md) | Frontier task lifecycle: temporary dedup, scheduling, retry authority, admission limits | Accepted |
| [017](ADR-017-fetch-runtime-boundary.md) | Fetch runtime boundary: one attempt per fetcher, outcomes as facts, frontier as the only retry | Accepted |
| [018](ADR-018-fetch-engine-retention.md) | Fetch engines retained: httpx + Playwright; Scrapling and Selenium dropped (D14) | Accepted |
| [019](ADR-019-frontier-domain-inflight-limit.md) | Frontier per-domain in-flight limit, global across queues and hosts | Accepted |
| [020](ADR-020-page-revisions.md) | Page revisions: meaningful change as an additive identity beside page versions (contract 1.1, `page.changed`) | Accepted |
| [021](ADR-021-filter-rules-and-admission.md) | Filter rules as durable, versioned data; filtering at admission | Accepted |
| [022](ADR-022-stream-retention-and-relay-retry.md) | Event streams bounded by bytes, never trimmed past unread entries; relay retries in-process | Accepted |
| [023](ADR-023-projection-readers-outside-stream-retention.md) | Rebuildable projections read the outbox, not a consumer group (P7 source profiles); ADR-022 unchanged | Accepted |
| [024](ADR-024-authoritative-outbox-readers.md) | Authoritative idempotent consumers may read the outbox with per-fact LWT claims (P8 resolver); ADR-022/023 unchanged | Accepted |
| [025](ADR-025-groupless-intake-and-gap-protocol.md) | Fingerprinter reads `encode.requested` without a group; gaps by stream counts, closed only by replay or explicit `accept-gap` (P9) | Accepted |
| [026](ADR-026-durable-intents-and-held-publication.md) | One-LWT commit point, durable intents + reconciler, events held until consumers exist (P9) | Accepted |
| [027](ADR-027-runtime-profiles-fail-closed.md) | Specs pin a runtime profile and precision; encoders outside it refuse (P9) | Accepted |
| [028](ADR-028-staged-deployment-and-tiered-retention.md) | Staged deployment, flexible GPU hosting and tiered retention | Accepted (topology / capacity open) |
| [029](ADR-029-time-limited-media-links-and-policy-resync.md) | Time-limited media links (contract 1.2), renewal of expired encode sources, re-admission of policy-refused pages | Accepted |

An ADR records one irreversible or expensive-to-reverse choice. Changing an
accepted ADR requires a new ADR that supersedes it.

**Numbering note (2026-12-04).** The fingerprinter repository carries a *proposed* document named
`ADR-028-vector-index.md` (in the fingerprinter repository). It is **not** this
repository's ADR-028 (staged deployment and tiered retention). Treat the vector-index document as "proposed
ADR, number to be assigned" until it is adopted and renumbered here (P10 decision D16 is still open).
