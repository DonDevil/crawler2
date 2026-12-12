# crawler2 documentation

Status words used throughout: *implemented*, *tested locally*, *validated on a single host*, *validated with synthetic fixtures*,
*validated against a real service using synthetic records*, *validated with real input data*, *simulated multi-host*,
*physical multi-host validated*, *blocked*, *deferred*, *owner decision required*, *not tested*. An unqualified "passed" is a bug in the docs.

| I want to… | Read |
|---|---|
| install and run it locally | [../installation.md](../installation.md), then [development.md](development.md) (test tiers, what CI runs) |
| use every CLI, setting and flow | [../usage.md](../usage.md) |
| understand a component | [architecture/](architecture/README.md) |
| call the operations API | [architecture/operational-api-contract.md](architecture/operational-api-contract.md) |
| know why something is built that way | [adr/](adr/README.md) |
| deploy, supervise, upgrade, roll back | [operations/deployment.md](operations/deployment.md) |
| watch it: metrics, SLOs, alerts, tracing | [operations/observability.md](operations/observability.md) |
| debug a stuck pipeline | [operations/runbook.md](operations/runbook.md) |
| back up, restore, rebuild | [operations/recovery.md](operations/recovery.md), [operations/backup-schedule.md](operations/backup-schedule.md) |
| understand the security model and its limits | [operations/security.md](operations/security.md) |
| see the current two-machine topology and open infrastructure work | [operations/two-machine-topology.md](operations/two-machine-topology.md), [operations/rf3-migration.md](operations/rf3-migration.md) |
| run the 7-day soak | [operations/soak.md](operations/soak.md) |

The vector index and matcher (P10) live in the fingerprinter repository. Development is paused; the project is not production-ready
(the M6 gate has not been passed).
