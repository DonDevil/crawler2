# Deployment, supervision, upgrade and rollback

Status: **units and launcher written and syntax-checked; never run on a deployed host.** The physical
topology (hosts, roles, disks) is undecided (TC-001); nothing below proves multi-host behaviour. The
single-host dev stack remains `docker-compose.yml` ("Development only").

## 1. Process supervision (TC-041)

systemd, because it is already on every Linux host and needs no new framework.

| File | Purpose |
|---|---|
| `deploy/systemd/crawler2-role@.service` | one template unit; the instance name is the **role** (`worker-http`, `worker-browser`, `worker-tor`, `extract`, `relay`, `admit`, `resolve`, `probe`, `hash`, `representations`, `intel`, `feedback`, `evidence-collect`, `exporter`) |
| `deploy/systemd/run-role` | the one place that maps a role to its command (`exec`, so systemd supervises the real process) |
| `deploy/systemd/crawler2.target` | groups the roles enabled on a host |
| `deploy/systemd/crawler2-role@worker-{browser,tor}.service.d/` | memory budget; **network isolation (example, untested)** |
| `deploy/systemd/crawler2.env.example`, `secrets.env.example` | configuration (0644) and credentials (0600), both `EnvironmentFile=` |
| `deploy/systemd/crawler2-soak.service` | runs the soak runner under a supervisor ([soak.md](soak.md)) |

Contract of the template unit:

* **Restart on failure with bounded back-off:** `Restart=on-failure`, `RestartSec=5`, `RestartSteps=6`,
  `RestartMaxDelaySec=120`; **5 failures in 10 minutes ends in `failed`** (`StartLimitBurst`), which is
  visible to alerts instead of crash-looping.
* **Start ordering:** `After=network-online.target`; each start first runs `crawler2-check --wait 120`, which
  exits 0 only when Redis, Scylla and MinIO all answer. Order across roles is not needed: consumers wait on
  their backends and are idempotent. Start data services first, then `relay`, then consumers, then
  worker pools, `exporter` last.
* **Graceful stop:** SIGTERM, 60 s. Workers return in-flight claims without charging the target;
  consumers leave unacknowledged entries for redelivery (handlers are idempotent). `SuccessExitStatus=0 143`.
* **Per-role memory cap** (`MemoryHigh/Max`) so a runaway process is stopped by its unit instead of by the
  host OOM killer picking a victim (on the dev laptop `oomd` has killed terminals).
* **Hardening:** `NoNewPrivileges`, `ProtectSystem=strict`, `PrivateTmp`, writable only under
  `/var/lib/crawler2` and `/var/log/crawler2`.

Verified: `systemd-analyze verify` (systemd 255) reports only the missing `/opt/crawler2` paths of a
host that has no installation; `bash -n run-role`. **Not verified:** that the units start, restart
or back off on a real host (no system-unit install was done on the dev machine).

## 2. Configuration validation
* `Settings()` is validated at process start (pydantic, `extra=forbid`): a typo in `CRAWLER2_*` aborts startup.
* With `CRAWLER2_ENVIRONMENT=prod` the process additionally **refuses to start** with a non-empty SSRF
  exemption list, missing Redis password / Scylla credentials, or a root-looking/short MinIO key
  ([security.md](security.md) §2).
* `crawler2-storage status` prints the schema state; roles that use repositories refuse an outdated schema.

## 3. Installation on a host (outline; the executable dev version is `docs/installation.md`)
1. `useradd --system crawler2`; unpack the release to `/opt/crawler2`; `uv sync --frozen` (Python 3.12).
2. `deploy/secure/provision-secrets.sh` on an admin machine; copy `crawler2.secrets.env` to
   `/etc/crawler2/secrets.env` (0600) and write `crawler2.env` from the example.
3. `install -m 644 deploy/systemd/crawler2-* /etc/systemd/system/`; `systemctl daemon-reload`.
4. `systemctl enable --now crawler2-role@<role>` for each role of this host; enable `crawler2.target`.
5. Browser hosts: `env/bin/playwright install --with-deps chromium`; then apply
   `isolation.conf` (replace the placeholders) before enabling `worker-browser`/`worker-tor`.

## 4. Upgrade
1. Read the release's migration list (`crawler2/storage/scylla/schema/V*.cql`); migrations are
   **forward-only** and additive (existing code keeps working on the new schema until it is stopped).
2. Take a backup first ([recovery.md](recovery.md) §1) and `crawler2-backup verify` it.
3. Stop producers (`worker-*`, `admit`), let consumers drain (`ConsumerStalled`/lag dashboards flat), stop the rest.
4. Install the new release; run `crawler2-storage migrate` **once**, as the administrative role.
5. Start in the order of §1. Confirm `crawler2-storage status` and the dashboards.
6. Flags that change behaviour stay off until decided: `CRAWLER2_FEEDBACK__ENABLED` (P11 OD-2).

## 5. Rollback
* **Code only (schema unchanged):** reinstall the previous release directory, restart roles.
* **After a migration:** the schema is newer than the old code. By code reading, `Migrator.require_current()`
  refuses a schema it does not recognise, so old code will not start against it. Roll *forward* with a fix,
  or restore the pre-upgrade backup into a **new** keyspace and repoint (`CRAWLER2_SCYLLA__KEYSPACE`).
  This path has not been rehearsed.
* Event contracts are additive (B.5 #5); a consumer on an older minor ignores new fields.

## 6. Not proven
Physical multi-host behaviour, RF=3, Redis HA/failover (single primary + AOF only), distributed MinIO,
network partitions, restart behaviour of the units, cross-host clock/identity behaviour, the real GPU host.

## Host firewall allowlist — Current Phase 5 audit and prepared change (NitKit, 2026-12-01) — NOT APPLIED

**Audit of NitKit (read-only).** `ufw` is installed and its service is active, but `ufw status verbose` reports **inactive**; `nft list ruleset`
shows only Docker's own tables. The host therefore has no inbound filtering. Reachable from the LAN today (`ss -lnt/-lnu`): `:22` (ssh,
socket-activated by `ssh.socket`, enabled), `:1716` TCP+UDP (`kdeconnectd`), `:5353/udp` (mDNS) and the published `192.168.29.226:29042` (the
isolated Scylla node). Everything else (the dev-stack Scylla/Redis/MinIO/Qdrant, CUPS, the local resolver stub) is loopback-only. A host
`redis-server` unrelated to the project listens on `127.0.0.1:6379`/`[::1]:6379` (loopback; owner and purpose not established, not touched).

**Why one `INPUT` rule is not enough.** Docker publishes `192.168.29.226:29042` with DNAT in `PREROUTING`, after which the packet takes the
`FORWARD` path. An `INPUT` rule for that port never sees it, so "allow 29042 from the crawler host only" must be a `FORWARD`-hook rule that
matches the *original* destination (`ct original proto-dst`). `deploy/firewall/host-allowlist.nft.template` has both: a default-drop
`input` chain for the host's own services and a `forward` chain that restricts the published DB port to the listed client addresses.

**Prepared, not applied.** `deploy/firewall/apply-host-allowlist.sh` renders and checks the rules (`--check`, syntax only, loads nothing),
and `--apply --revert-after N` loads them into a separate runtime-only table `inet c2_host` after arming a timer that deletes the table
(Docker's tables are never touched; `--keep` cancels the timer, `--remove` deletes the table). It refuses to run without an explicit SSH
decision (`--ssh-from CIDR` or `--no-ssh`) and rejects malformed arguments. Validated 2026-12-01: refusals work, the rendered ruleset passes
`nft -c`, and no table was loaded afterwards.

**Not verified (needs Dhanush-Ubuntu and your go-ahead):** that the crawler host can still connect to `29042` with the rules loaded, that
another LAN host cannot (no second source host was available), that DHCP renewal and Wi-Fi reconnect survive the default-drop `input` policy, and
that the Docker bridges (`br-*`, `docker0` are accepted by name) keep working. **Decisions for you:** whether SSH on this laptop is needed at
all (`--no-ssh` and disabling `ssh.socket` is the smallest surface), and whether KDE Connect/mDNS should stay open on the LAN
(`--allow-kdeconnect`, `--allow-mdns`). The rules are runtime-only: they vanish on reboot unless persisted separately, which is deliberately not done. IPv6 is not
filtered on the `forward` path because the DB port is published on IPv4 only.

## Docker and storage-service audit — Current Phase 5 (NitKit, 2026-12-01)

Scope: the **storage side** of the base `docker-compose.yml` (Scylla, Redis, MinIO) and the app image build, from `docker compose config` and
read-only inspection of the running dev stack. The crawler/browser deployment audit belongs to the crawler-side session. Nothing was changed or restarted.

**Sound already (verified from the effective config):** every image is pinned to a version tag (`scylla 6.2.3`, `redis 7.4.2-alpine`, MinIO release
tag, `python 3.12.11-slim-bookworm`); every service has a health check, `restart: unless-stopped`, a memory and CPU limit (scylla 2 GiB/2 CPU,
redis 1 GiB, minio 512 MiB, app 512 MiB); the app waits for `service_healthy` on all three backends; published ports bind to `127.0.0.1` only;
data is on named volumes (`scylla-data`, `redis-data`, `minio-data`); the app runs as a non-root user with a read-only root filesystem and a
container health check. Redis runs with `appendonly yes`, `appendfsync everysec`, snapshots, and `maxmemory-policy noeviction`, so the frontier is not
silently evicted. Volume persistence across container replacement was demonstrated for Scylla (container removed and recreated on the same volume, data
byte-identical, including the 2026-12-01 migration rehearsal).

**Gaps found:**
1. **The running app image on NitKit is stale and unidentifiable** (host-specific: the crawler host's image was a different build, see its audit below). `localhost/crawler2-app:dev` on NitKit was built 2026-10-24 and carries no revision label (only Compose's
   own labels), so nothing says which commit is running. It lacks the newer tests and code (storage integration tests had to be run by overlaying the
   repo). Recommend tagging with the commit and adding `org.opencontainers.image.revision`, and rebuilding as part of deployment.
2. **Build is only partly reproducible.** Dependencies are pinned with `==` (32 of 33 lines) but without hashes (`--require-hashes` unused), `uv.lock`
   is not what the Dockerfile installs, and base images are pinned by tag, not digest. The default `REQUIREMENTS` is `requirements-dev.txt`, so the default
   image includes development dependencies.
3. **Secrets in the base compose are literals from `.env`** (`MINIO_ROOT_PASSWORD`, the app's MinIO key and secret appear verbatim in `docker compose config`).
   Acceptable for the development stack; the secure overlay (`docker-compose.secure.yml` + `provision-secrets.sh`) is the production path and has not been
   deployed on this host.
4. **No container hardening options** (`cap_drop`, `no-new-privileges`) on any service; `scylla`/`redis`/`minio` run with image defaults.
5. The base Scylla runs `--developer-mode 1`, with no authenticator and no TLS (known; the migration procedure is prepared, not executed).

**Not verified:** automatic restart after a crash (killing the shared dev containers was not done), cross-machine Compose networking, resource-limit
behaviour under load, and a rebuild from scratch. Owners: items 1–2 and 4 are image/deployment work for the crawler side; 3 and 5 are covered by the
secure overlay and the live-migration procedure.

### Host firewall — decision recorded (user, 2026-12-01) — still NOT APPLIED

The user wants **SSH and mDNS to remain reachable** on NitKit and does **not** need KDE Connect. The allowlist therefore keeps `--ssh-from …` and
`--allow-mdns` and omits `--allow-kdeconnect`. Nothing has been loaded; this records the intended policy only.

Because the developer moves between networks and routers, a single fixed `--ssh-from` CIDR would lock SSH out on the next network. The script accepts
`--ssh-from` repeatedly, so the proposed invocation allows SSH from the private address ranges instead of one subnet, and still blocks it from public
addresses:

```
deploy/firewall/apply-host-allowlist.sh --lan-iface <if> --db-client <crawler host IP> \
    --ssh-from 192.168.0.0/16 --ssh-from 10.0.0.0/8 --ssh-from 172.16.0.0/12 --allow-mdns --check      # then --apply --revert-after 180
```

Consequences to know before applying: (1) `--db-client` is also an address that changes with the network, so the allowed crawler-host IP must be
updated whenever either machine moves (the same address-change procedure as the certificate); (2) SSH is still password/key-authenticated on every
private network the laptop joins, so key-only authentication on `sshd` is the real protection (not audited here: `/etc/ssh/sshd_config` was not
inspected); (3) mDNS stays open to the whole LAN by request; (4) with the default-drop `input` chain, anything else listening on a wildcard address
becomes unreachable from the LAN, which is intended. **Open before applying:** a connectivity test with the crawler host and the `sshd` hardening check.

## Docker and crawler-image audit — Current Phase 5 (Dhanush-Ubuntu, 2026-12-01)

Scope: the crawler side (`docker/app/Dockerfile`, `docker-compose.yml`, the local dev stack on Dhanush-Ubuntu). The
storage services are audited above by NitKit. Evidence is from `docker inspect`, builds and restarts on this host.

**Already sound (no change).** Pinned base `python:3.12.11-slim-bookworm`; dependencies installed from the version-pinned
`uv.lock` exports; multi-stage build; non-root user (uid 10001); `read_only` root filesystem with a 64 MB tmpfs `/tmp` and
one scratch volume; `init`; memory 512 MB / 1 CPU limits; `restart: unless-stopped`; healthcheck `crawler2-check`
(Redis + Scylla + MinIO); `depends_on` with `service_healthy`; not privileged, no added capabilities; data services publish on
`127.0.0.1` only; state lives in named volumes.

| # | Finding | Evidence | Action |
|---|---|---|---|
| F1 | The running image was stale and unlabelled: built 2026-11-20 18:11 (+05:30) and it did not contain `crawler2.core.egress_proxy`; nothing identified the commit | `docker exec … python -c "import crawler2.core.egress_proxy"` → `ModuleNotFoundError`; no revision label | **Fixed**: `GIT_REVISION` build arg → `org.opencontainers.image.revision` label (Dockerfile, compose `build.args`, Makefile exports `git rev-parse --short=12 HEAD`). App container recreated; module present. The first label (`07d87d99cd4e`) was the parent commit because that build came from an uncommitted tree, so the Makefile now uses `git describe --always --dirty` and appends `-dirty` in that case |
| F2 | Default image carries dev tools (`pytest`, `ruff`, `mypy`) and copies `tests/` and `benchmarks/p2-storage` (730 MB) | `pip list` in the container | **Not changed** (the dev stack runs in-container tests). Production should build `--build-arg REQUIREMENTS=requirements.txt`: built and checked, 578 MB, no dev tools, `crawler2-worker`/`crawler2-check` present |
| F3 | Builds are version-pinned but not byte-reproducible: 0 hashes in `requirements*.txt`; base image by tag, not digest | `grep -c -- --hash` = 0 | Not changed. Recommended: export with hashes and pin the base digest for the production build |
| F4 | Default Docker capabilities and privilege escalation were left on | `HostConfig.CapDrop` empty | **Fixed**: `cap_drop: [ALL]`, `security_opt: no-new-privileges:true` on the app service. Verified in the recreated container: healthy, `crawler2-check` 3/3 backends ok, 71 unit tests (including the egress-proxy socket tests) pass. `pids_limit` still unset (recommended) |
| F5 | **No browser in the app image** (Playwright package, no Chromium or OS libraries), so `--pool browser` could not run in a container | `~/.cache/ms-playwright` absent in the container | **Closed 2026-12-01** (Dhanush-Ubuntu): Dockerfile target `browser` and compose service `worker-browser`, see "Browser worker image" below. Still open for it: hash-pinned build, size (2 GB), load behaviour in a container |
| F6 | Workers are not compose services: the app container idles (`sleep infinity`) and workers are started by hand with `docker compose exec` — no supervision or restart policy for workers | `CMD` in the Dockerfile; compose has no worker services | Open; production supervision is the systemd design in §1 above |
| F7 | Dev secrets: MinIO root credentials come from `.env` as environment literals; the base Redis has no auth (the ACL overlay `docker-compose.secure.yml` exists, not provisioned by default) | compose env block; see the Redis ACL section | Dev-only by design; cross-reference NitKit's Redis ACL work |

Restart and persistence (dev stack, `docker restart`, no flush): Redis (AOF on) came back healthy in 6 s and a marker key
survived; Scylla came back healthy in 17 s with the same row count (19 `fetch_attempts` rows in the throwaway keyspace
`c2_p5_acl`) ; all four containers healthy with 0 restarts afterwards; the app container was recreated cleanly.

**Not verified.** A crawler worker running *inside* a container against the remote TLS Scylla (tests ran on the host);
the browser pool in a container (F5); the compose two-host profile; resource-limit adequacy under load (512 MB app memory
was only exercised idle); image scanning/SBOM. The running app container still has the dev tools (F2) because the default
build is the dev build.

### Browser worker image — built and verified (Dhanush-Ubuntu, 2026-12-01)

**What it is.** Not a new pool: `crawler2-worker --pool browser` already existed and ran on the host. The new Docker image lets that same
pool run in a container. `docker/app/Dockerfile` has a new final stage `browser` (the existing `runtime` stage is unchanged and stays
browserless; the app services in `docker-compose.yml` now say `target: runtime`). It adds Chromium and its OS libraries with
`playwright install --with-deps chromium` into `/opt/ms-playwright`. Chromium's revision is fixed by the pinned Playwright 1.62.0:
**revision 1234, Chromium 151.0.7922.34**. Compose service **`worker-browser`** (profile `browser`): image
`localhost/crawler2-browser:dev`, `crawler2-worker --pool browser`, runtime requirements only (`REQUIREMENTS=requirements.txt`),
non-root uid 10001, read-only root, `cap_drop: ALL`, `no-new-privileges`, `init`, 512 MB tmpfs `/tmp` (Chromium writes its profile there),
`mem_limit: 1536m`, the same healthcheck and `depends_on` as the other app services. Run it with
`docker compose --profile browser up -d --build worker-browser`.

**Sandbox note.** Playwright starts Chromium without Chromium's own sandbox (its default); in the container the isolation is the
container itself (non-root, read-only root, no capabilities, no privilege escalation), and all browser traffic goes through the
in-process egress proxy.

**Verified (this host, one run each):**

| Check | Result |
|---|---|
| Build (cold apt/Chromium download) | succeeded in 5 min 31 s; image **2 GB** (runtime-only image 578 MB, so Chromium and libraries add about 1.4 GB) |
| `scripts/smoke-browser-image.sh` (hardened flags, loopback only) | Chromium **151.0.7922.34** launched; exempt page fetched through the egress proxy; the rejected redirect, sub-resource and popup paths reached the non-exempt listener **0** times; 4 proxy rejections; exit 0 |
| Real FilmHub page from inside the hardened container over the LAN | `outcome ok`, HTTP 200, 12 445 bytes, 45 links, 12 requests, all 12 allowed by the proxy (exempt `/32`) |
| Compose service `worker-browser` against the dev stack (temporary override file outside the repo for the LAN names, a throwaway keyspace and `--max-claims 2`) | healthy; hardening flags confirmed by `docker inspect`; 2 browser tasks claimed, both `ok` (HTTP 200, 1.6 s and 4.0 s), 0 lost, recorded (`fetch_attempts` 19 to 21); frontier audit empty. The container then restarted once because that test override exits after 2 claims (restart policy) |
| Verified-TLS connection from a hardened container to NitKit's isolated Scylla | connected with the CA mounted read-only, credentials via an env-file, read 14 rows of `review_candidates`; `CREATE TABLE` refused (`Unauthorized`) |

**Not verified.** A browser worker in a container *recording* to the remote TLS Scylla (only connection, read and DDL refusal were
tested from a container; recording was tested to the dev Scylla); load behaviour (several contexts, memory under `mem_limit`,
tmpfs fill, restarts after a Chromium crash inside the container); Tor in a container; image scanning/SBOM; a hash-pinned or
digest-pinned build. The 2 GB size could probably be reduced (for example by installing only the headless shell); that was not tried.
Compose still has no restart/supervision story for the HTTP, extractor, relay and admission processes (finding F6 above).
