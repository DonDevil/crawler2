# crawler2 architecture

Current-state architecture, by component. Decisions live in
[`../adr/`](../adr/); how each phase got here lives in
[`../phases/`](../phases/); the plan is [`../v2-phase-plan.md`](../v2-phase-plan.md).

## Where state lives

| Store | Holds | Authority | Loss tolerance |
|---|---|---|---|
| **ScyllaDB** (`crawler2` keyspace) | durable knowledge: URLs and domains ever seen, fetch attempts, page observations/versions, links, media, evidence metadata, outbox, processed-event markers | authoritative | none (RF=3 in production, ADR-002/-012) |
| **MinIO** | raw immutable objects (page snapshots, media artefacts) | authoritative for bytes | none (ADR-003/-014) |
| **Redis** | hot execution/coordination state: the frontier (what is executable now, leases, politeness gates), event transport (Streams) | **not** authoritative | bounded: lost frontier state is re-derived from Scylla by admission; events are re-published from the outbox |
| process memory / scratch | caches only | none | total (ADR-006: no authoritative local state) |
| analytics root (`var/analytics`, P13) | Parquet exports of Scylla, derived graphs/clusters, run records | **derived** (never read by the crawler) | total: re-export from Scylla |

**Deployment and storage policy (ADR-028).** Staged deployment: the system is developed and qualified on one local host and
grows host by host when measured workload requires it; the multi-host production topology is not yet defined. GPU hosting is
by role configuration (no permanent GPU host). Storage is tiered: recent operational data and active indexes on SSD/NVMe,
older snapshots and bulk evidence on HDD/bulk, long-retention evidence on separately retained storage, temporary data under
explicit retention. Tiering is not yet implemented in code and production capacity is not yet calculated. Status of every
infrastructure blocker: [benchmarks/wp1/blockers.md](../benchmarks/wp1/blockers.md).

Rule of thumb: *durable knowledge → Scylla, executable state → Redis.*
"Seen historically" (Scylla) is not "currently scheduled" (Redis).

## Components (implemented so far)

| Component | Package | Doc |
|---|---|---|
| Configuration, identity, observability | `crawler2/core` | [P0](../phases/p00-foundations/what-was-built.md) |
| Contracts (IDs, models, events) | `contracts/` | [P1](../phases/p01-contracts/what-was-built.md) |
| Storage: repositories, object store, outbox/relay | `crawler2/storage` | [P2](../phases/p02-storage/what-was-built.md) |
| Frontier & scheduling | `crawler2/frontier` | [frontier.md](frontier.md), [P3](../phases/p03-frontier-scheduling/p3-frontier-scheduling.md) |
| Fetch layer & worker pools | `crawler2/crawlers` | [fetch-workers.md](fetch-workers.md), [P4](../phases/p04-fetch-workers/p4-fetch-layer-worker-pools.md) |
| **Control Center operational contracts** (audit: what the separate Control Center can rely on today, tracing contract, requirements for a future API) | `docs/architecture` | [control-center-contracts.md](control-center-contracts.md) |
| **Strict navigation** (link classification → provenance → Redis task context → policed HTTP/browser fetch → `NavigationRecord`; off by default) | `crawler2/crawlers/policy.py`, `crawler2/extraction/linkclass.py` | [strict-navigation.md](strict-navigation.md) |
| Extraction & page intelligence | `crawler2/extraction` | [extraction.md](extraction.md), [P5](../phases/p05-extraction-page-intelligence/) |
| Filter engine & discovery | `crawler2/filtering`, `crawler2/discovery` | [filter-discovery.md](filter-discovery.md), [P6](../phases/p06-filter-discovery/) |
| **Crawl intelligence** (source health: outbox projection + optional admission advice, off by default) | `crawler2/intelligence` | [intelligence.md](intelligence.md), [P7](../phases/p07-crawl-intelligence/) |
| **Match feedback** (`match.found` → source/template evidence → bounded admission priority, off by default) | `crawler2/intelligence/feedback*.py` | [match-feedback.md](match-feedback.md), [P11](../phases/p11-feedback-loop/) |
| **Evidence collector & finalizer** (`match.found` → candidate → validated, append-only finalized versions → case package; technical baseline, ADR-005 open) | `crawler2/evidence` | [evidence.md](evidence.md), [P12](../phases/p12-evidence-collector/) |
| **Analytics** (offline: token-range export → revisioned Parquet → DuckDB reports, graph, site/template clustering; read-only on Scylla) | `crawler2/analytics` | [analytics.md](analytics.md), [P13](../phases/p13-analytics/) |
| **Media registry & identity** (levels 1–3: resolver from the outbox, ADR-024; probe/hash and encode requester per increment) | `crawler2/media` | [media-registry.md](media-registry.md), [P8](../phases/p08-media-registry/) |
| **Fingerprinter encoder** (separate service, fingerprinter repo: group-less intake ADR-025, intents/held publication ADR-026, runtime profiles ADR-027; crawler2 side = P8 adapter + cross-service test) | fingerprinter `fingerprinter/` | [fingerprinter-encoder.md](fingerprinter-encoder.md), [P9](../phases/p09-fingerprinter-encoder/) |

Workers (P4) claim from the frontier through its public API only, write
attempts, observations and raw snapshots through the P2 repositories and
object store, and never touch Redis structures directly. Extraction (P5)
consumes `page.observed`, reads the snapshot once, parses it once and
writes links, revisions and archival decisions through the P2 repositories.
Discovery (P6) consumes `urls.discovered`, applies the filter and the static
M1 scope/revisit rules and admits through the frontier API; browser pools
consult the same filter through the P4 interception hook.

**Operations** (P14, groundwork): deployment and supervision, observability (metrics, SLOs, alerts, tracing),
runbook, backup/restore/rebuild, security model and the 7-day soak are in
[../phases/p14-production-hardening/](../phases/p14-production-hardening/README.md). Those documents
state exactly what was verified and what was not.
