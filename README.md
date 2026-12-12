# crawler2 — anti-piracy crawler V2

Second-generation crawler for the anti-piracy pipeline: a Redis frontier feeding HTTP, Tor and browser fetch pools, with durable
state in ScyllaDB and raw objects in MinIO, an outbox-driven event pipeline (extraction, filtering and discovery, crawl intelligence,
media registry, evidence collector, offline analytics) and an operations HTTP API for the Control Center. The V1 crawler
(`../crawler`) is a separate repository.

> **Status: development is paused; not production-ready.** The production-hardening gate (M6) has not been passed. Highlights:
>
> | Area | State |
> |---|---|
> | Frontier, fetch workers, storage, extraction, discovery, media registry | implemented and tested |
> | Fingerprinter encoder (P9) | complete for its approved scope; lives in the `fingerprinter` repository; FP16 stays gated |
> | Vector index and matcher (P10) | `fingerprinter` repository; gate M3 not passed, `match.found` publication held |
> | Feedback loop (P11) / evidence collector (P12) | implemented; M4 and M5 not passed (ADR-005 open) |
> | Analytics (P13) | implemented; validated on synthetic fixtures only |
> | Production hardening (P14) | groundwork only: SSRF guard, metrics/alerts/dashboards, supervision units, backup tooling, soak harness (the 7-day soak has not run) |
> | Live Scylla node | secured (auth, TLS, least-privilege roles), schema V001–V016, single node RF=1 with an off-machine daily backup; firewall, live Redis ACL and an RF=3 cluster are **not** done |

## Documentation

| | |
|---|---|
| [installation.md](installation.md) | install and run the development stack |
| [usage.md](usage.md) | every CLI, setting and operator flow |
| [docs/architecture/](docs/architecture/README.md) | current-state architecture by component, incl. the [operations API contract](docs/architecture/operational-api-contract.md) |
| [docs/adr/](docs/adr/README.md) | architecture decision records |
| [docs/operations/](docs/operations/) | deployment, observability, runbook, recovery, security, soak, current topology |
| [docs/development.md](docs/development.md) | test tiers and CI |

## Quick start

```bash
cp .env.example .env            # then change MINIO_ROOT_PASSWORD
make install                    # uv sync into ./env (Python 3.12)
make check                      # ruff + mypy + pytest (no network needed)
make schemas                    # regenerate contract JSON Schemas after a contract change

make up                         # Redis, ScyllaDB, MinIO + app container
docker compose exec app crawler2-storage migrate   # crawler2 keyspace + raw bucket (idempotent)
make validate-stack             # both compose profiles, end-to-end
scripts/test-crawlers.sh        # P4 fetch tier from the host (browsers, fixture web)
make down
```

Configuration is one typed schema (`crawler2/core/configuration/settings.py`);
every field is overridable via `CRAWLER2_<FIELD>` / `CRAWLER2_<SECTION>__<FIELD>`.

## Layout

| Path | Purpose |
|---|---|
| `crawler2/core` | typed settings (`core/configuration`), worker identity, structured logging and Prometheus metrics, SSRF guard (`netguard.py`), worker registry |
| `crawler2/storage` | Scylla repositories and migrations, MinIO object store, outbox relay, consumer idempotency, `crawler2-storage` |
| `crawler2/frontier` | Redis frontier: queues, shared politeness gate, leases, retries, admission limits, run limits |
| `crawler2/crawlers` | worker runtime, http/tor/browser fetchers, strict-navigation policy, recorder, `crawler2-worker` |
| `crawler2/extraction` | page parsing, link classification, revisions, `crawler2-extract` |
| `crawler2/filtering`, `crawler2/discovery` | filter engine, seeds/search discovery, admission, `crawler2-filter`, `crawler2-discover` |
| `crawler2/intelligence` | source health and match feedback, `crawler2-intel` |
| `crawler2/media` | media registry, probe/hash, encode requester, `crawler2-media` |
| `crawler2/evidence` | evidence collector and finalizer, `crawler2-evidence` |
| `crawler2/analytics` | offline Parquet/DuckDB analytics, `crawler2-analytics` |
| `crawler2/ops_api` | operations HTTP API, `crawler2-ops` |
| `crawler2/ops` | backup create/verify/restore/prune, `crawler2-backup` |
| `crawler2/diagnostics` | `crawler2-check`, `crawler2-exporter`, `crawler2-trace` |
| `crawler2/soak` | soak harness, `crawler2-soak` |
| `contracts/` | `antipiracy-contracts` 1.2.0: IDs, models, events, JSON Schemas, compatibility fixtures (shared with the fingerprinter) |
| `deploy/` | systemd units, Prometheus/Alertmanager/Grafana as code, secure/TLS/firewall provisioning, ops helpers |
| `docker/`, `docker-compose*.yml` | dev stack (profiles `single`, `two-host`, `browser`) and the secure, Redis-ACL and TLS overlays |
| `scripts/` | stack validation, per-area test tiers, backup rehearsal, soak configs |
| `tests/` | unit, contract, integration tests and the local fixture web server |

## Related repositories

The `fingerprinter` repository holds the encoder (P9) and the matcher (P10); `control` holds Master Control, the host agent and the
dashboard, which drive crawler2 through its CLIs and the operations API; `crawler` is the V1 crawler.
