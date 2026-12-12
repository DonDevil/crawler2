# Development

Setup and everyday commands are in the [README](../README.md#quick-start).
This page covers running the test tiers and the known limits of the development machine.

## Test tiers

| Tier | Needs | Command |
|---|---|---|
| unit + contract | nothing | `make check` (ruff, mypy strict, pytest) |
| integration, all | compose stack | `make validate-stack` (runs `tests/integration` inside the app containers) |
| integration, one area from the host | compose stack | see below |

### What CI runs (`.github/workflows/ci.yml`)

| Job | Runs | Notes |
|---|---|---|
| `quality` | `make lint`, `make typecheck`, `make test` (unit + contract, no services), systemd unit verification, synthetic soak dry run | |
| `browser` | `tests/contract/crawlers` with Chromium (`RUN_BROWSER_TESTS=1`), incl. the SSRF guard in a real browser | |
| `observability` | `promtool check config/rules` + `promtool test rules`; secured-compose `config -q` | |
| `tiers` | `scripts/test-extraction\|filter-discovery\|media\|evidence\|analytics\|feedback\|intelligence.sh` against the compose stack | |
| `compose` | `scripts/validate-stack.sh` (P0–P2, both profiles) | |

CI is defined in `.github/workflows/ci.yml`. The workflow has been validated as YAML and its commands run locally; no hosted run result is recorded in this repository, so treat the CI jobs as unconfirmed on GitHub.
**Not in CI by design** (need hardware, licensed media or elapsed time): GPU/encoder tiers
(`scripts/test-fingerprinter-p9.sh`, fingerprinter repo), `scripts/test-crawlers.sh` with the live stack and
multi-host tiers (`test-media-two-host.sh`) and the 24 h/7-day runs. The contract-compatibility check
against the fingerprinter pin (`antipiracy-contracts` 1.2.0) runs only where both repositories are checked out.

Integration tests are marked `integration` and skipped unless
`RUN_INTEGRATION_TESTS=1`. Tests that need only Redis (the frontier) can
run from the host against the published Redis port:

```bash
make up
CRAWLER2_REDIS__HOST=127.0.0.1 CRAWLER2_REDIS__PORT=16379 RUN_INTEGRATION_TESTS=1 \
  env/bin/pytest -p no:cacheprovider tests/integration/frontier
```

Frontier tests use Redis db 9 and a random namespace per test, inject a
controllable clock (no sleeping on lease/backoff timers) and assert
`audit()` on teardown. The property-based state machine
(`test_state_machine.py`) runs 60 examples × 40 steps (~35 s).

### P7 crawl intelligence (host)

```bash
make up
scripts/test-intelligence.sh        # P7 + discovery unit tests, projection failure injection, admission
```

It uses the throwaway keyspace `crawler2_it_p7_host` and private stream
prefixes and frontier namespaces. The failure-injection test waits for
minute buckets to close, so it takes about 1.5 min.

### P12 evidence (host)

```bash
make up
scripts/test-evidence.sh -q                                    # P12 unit + real-stack tests (~40 s)
P12_CASE_OUT=var/p12-fixture-case scripts/test-evidence.sh -q  # also writes the review package
```

Keyspace `crawler2_it_p12_host`, a test bucket and private stream prefixes;
nothing is fetched. The package directory must not exist yet (export never
overwrites).

### P13 analytics (host)

```bash
make up
scripts/test-analytics.sh -q        # P13 unit tests (synthetic) + real-Scylla export test (~2 min)
env/bin/pytest -q tests/unit/analytics   # unit only, no stack (~80 s)
```

Keyspace `crawler2_it_p13_host` (dropped and recreated per session), a test
bucket and private stream prefixes; exports go to pytest temporary
directories. Nothing is fetched. Operator commands:
[architecture/analytics.md](architecture/analytics.md).

### P11 match feedback (host)

```bash
make up
scripts/test-feedback.sh -s         # P11 unit tests + the M4 replay on Scylla/Redis (~30 s)
```

Keyspace `crawler2_it_p11_host`, private stream prefixes, frontier
namespaces in Redis db 9. `-s` prints the `P11-M4-REPLAY` measurement line.

P7 runtime use needs `crawler2-storage migrate` first (V004). The source
reader `crawler2-intel sources run` is started by the operator, one
instance; there is no compose service for it.

WHAT (increment 3) is an offline library with unit tests only (`tests/unit/intelligence/test_what.py`, part of `make check`).

### P8 media registry (host and two-host)

```bash
make up
scripts/test-media.sh                          # P8 unit tests + real Scylla/Redis suites
P8_SCYLLA_OUTAGE=1 scripts/test-media.sh       # also freezes Scylla ~25 s (outage test)
scripts/test-media-two-host.sh                 # rebuilds the image; C-11 and the two-host stages
```

`scripts/test-media.sh` uses the throwaway keyspace `crawler2_it_p8_host`
(recreated per session) and private Redis namespaces/stream prefixes. Its
resolver tests write `media.discovered` rows into private *future* outbox
buckets and drive an injected clock, so they never read another test's rows.
Two tests wait for real minute buckets to close (~3 min in total). The
two-host script uses keyspace `crawler2_p8_mh`. 

P8 runtime use needs `crawler2-storage migrate` (V005). Processes are
started by the operator (no compose service): see
[media-registry.md](architecture/media-registry.md).

### P4 fetch layer (host)

Fetcher contract, runtime, browser and end-to-end tests run **from the
host**: browsers live on the host (the app image has none), and the host
reaches Scylla directly at its container IP (the published port does not
work for the driver, the container IP does).

```bash
make up
env/bin/python -m playwright install chromium   # once; cached in ~/.cache/ms-playwright
scripts/test-crawlers.sh                          # contract + integration + browser tiers
RUN_BROWSER_TESTS=0 scripts/test-crawlers.sh      # without Chromium
scripts/test-crawlers.sh -k leak -s               # 1 000-page leak test with its report
```

The script reads `.env`, points Redis/MinIO at the published ports and
Scylla at the container IP, and uses the throwaway keyspace
`crawler2_p4_it` and bucket `crawler2-p4-it`. Without the stack,
`make check` still runs the fetcher contract suite (HTTP and Tor against
the fixture web and a SOCKS5 fixture) and the unit tests.

Scylla-backed tests must run inside the app containers (the Scylla driver
cannot use the published port from the host); the image bakes in `tests/`,
so run `make up` after changing tests. In containers add
`-p no:cacheprovider` (read-only root filesystem).

### P5 extraction (host)

```bash
make up
scripts/test-extraction.sh        # unit + storage integration incl. the page.observed → page.changed loop
```

Same approach as P4 (Scylla at its container IP). The storage suite uses the
throwaway keyspace `crawler2_it_p5_host` (dropped and recreated per run)
and bucket `crawler2-it-p5-host`. Golden extraction results are regenerated
with `UPDATE_GOLDEN=1 env/bin/pytest tests/unit/extraction/test_golden.py`
(only for an intended change, together with an `EXTRACTOR_VERSION` or hash
tag bump).

### P6 filter + discovery (host)

```bash
make up
scripts/test-filter-discovery.sh    # unit + Scylla rule store + M1 fixture loop + Chromium interception
```

Throwaway keyspace `crawler2_it_p6_host`, bucket `crawler2-it-p6-host`.

### P14 hardening tools (host)

```bash
env/bin/pytest -q tests/unit/soak tests/unit/ops tests/unit/test_exporter.py tests/unit/test_trace.py \
  tests/unit/test_observability_config.py tests/unit/crawlers/test_ssrf_pagefetch.py   # no services
RUN_BROWSER_TESTS=1 env/bin/pytest -q tests/contract/crawlers                          # Chromium
env/bin/crawler2-soak dry-run scripts/soak/dryrun-synthetic.toml                       # 2 min, synthetic
sg docker -c "env/bin/python scripts/backup/rehearsal.py"                              # local backup->restore rehearsal
```

Running the integration suites as the **restricted Redis user** (ACL) is documented in
[operations/security.md](operations/security.md).

## V1 is read-only

`~/anti_piracy/crawler` is the reference implementation. Never edit, reformat or migrate it from this repository.

## Development-environment limitations

- **Disk.** The Ubuntu development environment, including Docker's data
  root, runs from an external 5 400-rpm USB HDD. Scylla and MinIO are
  disk-bound on it, which is why **P2's 10× storage-latency gate is still
  open**. This is a property of
  the development machine, not of the P2 design. The machine's internal
  NVMe holds Windows and is intentionally not modified; no Docker data or
  volumes are moved to it. The P2 latency benchmark will be re-run under
  WSL on the NVMe or on another high-IOPS environment.
- **Redis** in compose runs with AOF on and a 1-CPU limit.
- Host: 12 cores, 15 GB RAM, RTX 2050 (4 GB); the full stack must fit
  alongside browsers.
