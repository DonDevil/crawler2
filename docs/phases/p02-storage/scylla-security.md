# Scylla authentication, TLS and two-machine deployment

> Workstream: Scylla-side. Execution host of every test below: **NitKit** (i5-11400H). Target service:
> a local throwaway Scylla on NitKit (loopback) and the local dev node. The intended database host is
> `Dhanush-Ubuntu`; **nothing was deployed or tested there and no cross-machine test was performed.**
> (Originally labelled "A15" from the assignment prompt; that label was wrong. See
> `workspace/project/machine-and-workstream-reference.md`.)

Status legend: **Tested** = executed against a live Scylla; **Impl** = code written, not run end-to-end;
**Open** = not done.

## Client settings (`CRAWLER2_SCYLLA__*`)

| Variable | Meaning |
|---|---|
| `CONTACT_POINTS`, `PORT` | LAN address of the DB host (not a Compose service name across machines) |
| `USERNAME`, `PASSWORD` | application role; required when `CRAWLER2_ENVIRONMENT=prod` |
| `TLS_ENABLED=true` | verified TLS (≥ TLS 1.2, `CERT_REQUIRED`, hostname check). There is **no** switch to disable verification |
| `TLS_CA_FILE` | PEM of the CA that signed the server cert (only the CA certificate is distributed) |
| `TLS_SERVER_NAME` | name checked against the cert when contact point is not a SAN entry |
| `TLS_CLIENT_CERT_FILE`/`_KEY_FILE` | optional mutual TLS (client side Impl; server `require_client_auth` is false) |
| `PLAINTEXT_ACKNOWLEDGED=true` | only way `prod` accepts plaintext; used solely by the loopback single-machine overlay |
| `RECONNECT_BASE_DELAY_S` / `_MAX_DELAY_S` | driver reconnect back-off to a down node (1 s → 30 s) |

`prod` startup refuses: missing credentials, **and now** TLS off without the explicit acknowledgement.
TLS options with `TLS_ENABLED=false` are a configuration error (no silent plaintext).

## Server side

`docker-compose.tls.yml` (with the base and secure files) runs Scylla with `PasswordAuthenticator`,
`CassandraAuthorizer`, `--options-file deploy/tls/scylla-tls.yaml` (client encryption enabled → the
native port 9042 is TLS-only, no plaintext listener), `--rpc-address 0.0.0.0`,
`--broadcast-rpc-address $SCYLLA_ADVERTISE_ADDR`, and publishes 9042 only on `$SCYLLA_BIND_ADDR`
(the compose file refuses to start if either is unset). Certificates: `deploy/tls/provision-scylla-tls.sh`
(private CA; SAN = every name/IP clients use **and** the advertised address). Keys live in git-ignored
`secrets/tls/`.

Startup checklist on the DB host: (1) `sysctl fs.aio-max-nr` ≥ 1048576 persistently
(`/etc/sysctl.d/`), (2) provision secrets and certs, (3) `docker compose … up -d scylla`,
(4) `crawler2-storage migrate`, (5) create the app role (security.md §2.1), (6) drop/disable
the default `cassandra` superuser, (7) firewall tcp/9042 from crawler hosts only.

## What was tested (execution host NitKit; isolated single node; loopback only; 2026-11-29)

| Check | Result |
|---|---|
| Server log: "Enabling encrypted CQL connections… (encrypted)", no plaintext 9042 | Tested |
| Client with CA + credentials | connects; driver discovery returns `rpc_address=127.0.0.1` (the advertised one) |
| Wrong `tls_server_name` | refused (certificate verify failed) |
| TLS with private CA absent from trust store | refused |
| Wrong password | `AuthenticationFailed` surfaced as `StorageUnavailableError` |
| Plaintext client against the TLS port | refused |
| Migrator fresh init, upgrade V007→V008, tamper, concurrency, navigation tests | 8/9 pass over TLS+auth (9/9 on the live dev node) |

**Not tested:** any connection from a second machine; hostname verification against the real LAN
address; firewall; `require_client_auth`; the least-privilege app role (the test used the default superuser);
certificate rotation; container restart with TLS; the compose healthcheck's `docker` health transition
(the probe command itself returned `true` on the live node). The one failing test over the throwaway
node (`test_tablet_keyspaces_are_flagged`) passes on the live node; cause not investigated.

## Failure semantics (unchanged by this work, stated for the record)

* DB down at startup: `ScyllaSession.connect` raises `StorageUnavailableError` after `connect_timeout_s`; the process does not start workers on a missing store.
* DB down during writes: the statement raises `StorageUnavailableError` after `request_timeout_s`; callers must not drop the record. Authoritative rows are written with the outbox row in one logged batch, so the relay (exponential back-off to 30 s) and replays are idempotent.
* Auth/TLS failure is not retried by the driver and appears as `NoHostAvailable` inside `StorageUnavailableError` (the message never includes the password).
* No Redis fallback; no unbounded in-process buffer exists or was added.

## Credential rotation

Create the new role/password, update `CRAWLER2_SCYLLA__PASSWORD` on each host, restart workers, then
`ALTER ROLE … ` the old one out. Certificates: reissue with `provision-scylla-tls.sh` (same CA keeps
clients valid; new CA means redistributing `ca.pem`), restart Scylla. Neither procedure was drilled.

## Update 2026-11-29 (second Scylla-side session, execution host NitKit) — deployment state

| Check | Result | Scope |
|---|---|---|
| Live `crawler2-scylla-1` | CQL `127.0.0.1:19042` only; `rpc_address: localhost`; **no authenticator, no TLS**; no `/etc/scylla/tls` | Docker/loopback, inspected, **not changed** |
| `fs.aio-max-nr` | 65536 in use of 65536 (the one dev node) → a second Scylla cannot start | live |
| Certificates | none existed. Generated in git-ignored `secrets/tls` (CA 5 y, server 1 y, SAN `NitKit, NitKit.local, localhost, scylla, 127.0.0.1, 192.168.2.3`); `openssl verify` OK | local file check only |
| `Dhanush-Ubuntu` from NitKit | plain `Dhanush-Ubuntu` does not resolve (as before), but **`Dhanush-Ubuntu.local` resolves via mDNS to `192.168.2.192` and answers ping (~2 ms)**: same `192.168.2.0/24` LAN | LAN, ICMP only; no TCP/TLS/CQL test |
| TLS + auth server behaviour | **not re-run** (that needs a second node; live node must not be stopped). The loopback results in the section above are from the earlier session and still stand | historical |
| Overlay / health probe | unchanged; `docker compose config` valid earlier | config only |
| NitKit LAN address | `192.168.2.3` on **Wi-Fi (DHCP)** — it can change; the certificate SAN and `SCYLLA_ADVERTISE_ADDR` must then be reissued. Prefer a DHCP reservation or Ethernet | — |

**Cross-machine test: NOT performed. Exact blocker layer: the server side.** No TLS-enabled Scylla is
listening on the LAN, and one cannot be started without (1) raising `fs.aio-max-nr` (needs root) and (2) the
operator accepting a LAN-bound port with an unverified firewall (`ufw` not readable without sudo).
Prepared, not run: `deploy/tls/run-isolated-tls-node.sh up` (throwaway node on its own volume, bound to one
LAN IP, TLS + auth). The crawler-side host then runs the steps in `scylla-implementation.md` §6
against `192.168.2.3:29042` with only `ca.pem` (copy `secrets/tls/ca.pem`; never the keys).

### Isolated TLS node attempt (2026-11-29, NitKit, third Scylla-side session)

`LAN_IP=192.168.2.3 deploy/tls/run-isolated-tls-node.sh up` was run once (certificates in git-ignored `secrets/tls`). The container started but
Scylla aborted at startup: `Could not setup Async I/O: Resource temporarily unavailable. The required nr_event (1) exceeds the limit of request
capacity in /proc/sys/fs/aio-max-nr (65536)` (`aio-nr` = 65536 = `aio-max-nr`, consumed by the live dev node). The container and its volume were
removed; the live node stayed healthy throughout. **The cross-machine TLS test is therefore blocked by host configuration**: an administrator must run
`sudo sysctl -w fs.aio-max-nr=1048576` (persist in `/etc/sysctl.d/`) before the isolated node can start. Nothing was exposed beyond the container's own
brief `192.168.2.3:29042` proxy, which had no working Scylla behind it.

## Phase 4 audit (2026-11-29, NitKit; static/safe checks only)

**State.** NitKit LAN address `192.168.2.3/24` on `wlp45s0` (DHCP lease, default route via `192.168.2.1`) — unchanged. Live node
`crawler2-scylla-1` is healthy, plaintext, unauthenticated, bound to `127.0.0.1:19042`. `fs.aio-nr = fs.aio-max-nr = 65536` — still exhausted,
so the isolated TLS node was **not** started again (it would fail identically).

**Certificate (`secrets/tls/scylla.pem`, git-ignored; `.gitignore:/secrets/`; keys mode 0600/0640).** CN `NitKit`; SAN `NitKit`, `NitKit.local`,
`localhost`, `scylla`, `127.0.0.1`, `192.168.2.3`; expires 2027-11-29. Matches the intended contact points and `--broadcast-rpc-address`.
The client context is `CERT_REQUIRED` with `check_hostname=True` (`session.py`); `tests/unit/storage/test_scylla_tls.py` covers it.
If the DHCP lease changes, the certificate no longer matches the advertised IP and clients fail verification: **reserve 192.168.2.3 for NitKit on the
router (DHCP reservation by MAC)** or use stable LAN DNS for `NitKit` and put that name in `CONTACT_POINTS`; regenerate only if the address must change.

**Compose validation.** `docker compose -f docker-compose.yml -f docker-compose.tls.yml config` renders with `SCYLLA_ADVERTISE_ADDR` and
`SCYLLA_BIND_ADDR` set: CQL published on `host_ip: 192.168.2.3` only, `PasswordAuthenticator`, `CassandraAuthorizer`, TLS options file,
`--broadcast-rpc-address` = LAN IP; without `SCYLLA_BIND_ADDR` it fails with the intended message. The `secure` overlay could not be rendered
here because `secrets/crawler2.secrets.env` has not been provisioned on this host (not generated: no credentials were created). Limitation:
Compose only requires the variable to be *set*; `SCYLLA_BIND_ADDR=0.0.0.0` is not rejected (the `run-isolated-tls-node.sh` helper does reject it).

**Remaining security risks.** `plaintext_acknowledged` is only checked in `environment=prod` and does not verify that the contact point is loopback.
The live dev node still uses the default `cassandra` role. Both are unchanged and acceptable only for the loopback dev stack.

**Backup/recovery (not qualified for TLS).** `crawler2.ops.backup` reaches Scylla through `docker exec <container> cqlsh` / the node's REST API with no
TLS or credential options, so it works only against the plaintext dev node and **cannot back up or restore the TLS+auth node as written**. It
snapshots the given keyspaces and `DESCRIBE KEYSPACE` (the migration-history table lives in the keyspace, so it is included), refuses to restore into
an existing keyspace and into the same name (never over a live database), and verifies checksums. `scripts/backup/rehearsal.py` (throwaway
`c2_drill_*` keyspaces/buckets) **could not be run**: MinIO credentials are not available in this shell and were not guessed. Backup/restore is
therefore *unverified in this phase* and TLS-capable backup is a deferred gap (needs cqlsh `--ssl`/credentials passthrough or a driver-based dump).

## Operator procedure: AIO headroom and the isolated cross-machine TLS node (NOT executed)

*Why.* Scylla sizes its asynchronous-I/O context from `fs.aio-max-nr`; the live node holds all 65536 slots, so a second Scylla process aborts at start.
Stopping the live node to make room is not acceptable for this test.

1. Check: `cat /proc/sys/fs/aio-nr /proc/sys/fs/aio-max-nr` (currently equal, 65536).
2. Raise (runtime, no reboot, takes effect immediately; only raises a ceiling, allocates nothing by itself): `sudo sysctl -w fs.aio-max-nr=1048576`.
3. Persist: `echo 'fs.aio-max-nr = 1048576' | sudo tee /etc/sysctl.d/99-scylla-aio.conf && sudo sysctl --system`.
4. Verify: `sysctl fs.aio-max-nr` → 1048576; `docker ps` shows `crawler2-scylla-1` still healthy (the live node is not restarted).
5. Start the isolated node (certificates already present, SAN contains the IP): `LAN_IP=192.168.2.3 deploy/tls/run-isolated-tls-node.sh up`, wait for `init - serving`
   in `docker logs scylla-tls-xhost`, then create a role/keyspace over TLS+auth, run `crawler2-storage migrate` against **that** node only. Firewall: allow
   tcp/29042 from `192.168.2.192` only. Copy only `secrets/tls/ca.pem` to Dhanush-Ubuntu; never `ca.key`/`scylla.key`.
6. Client (Dhanush-Ubuntu): `CRAWLER2_SCYLLA__CONTACT_POINTS=192.168.2.3 CRAWLER2_SCYLLA__PORT=29042 CRAWLER2_SCYLLA__TLS_ENABLED=true CRAWLER2_SCYLLA__TLS_CA_FILE=<ca.pem>` plus the role credentials; write and read back a navigation record.
7. Stop/remove only the test node: `deploy/tls/run-isolated-tls-node.sh down` (removes `scylla-tls-xhost` and its volume; the live node and volume are not named by the script).
8. Revert: `sudo rm /etc/sysctl.d/99-scylla-aio.conf && sudo sysctl -w fs.aio-max-nr=65536` (only if no Scylla process is using more than that). No reboot is required in either direction.

## Direct-IP qualification run (NitKit, 2026-11-30) — Phase 4 completion

> **Superseded for addresses and status by [Phase 4 closure run (2026-12-01)](#phase-4-closure-run-nitkit-2026-12-01) below.** This section is kept as the 2026-11-30 record: its `192.168.2.3` endpoint, `192.168.2.192` client address, "cross-machine pending" and "firewall not inspected" rows are historical. The machines changed networks; **an IP SAN is bound to one address, so the server certificate must be reissued whenever the DB host's LAN IP changes.**

Execution host **NitKit** (ASUS TUF F15 FX506HF), `wlp45s0` = `192.168.2.3/24`. No DNS/mDNS/`/etc/hosts` is used or assumed: clients connect to the IP.

| Level | Result | Evidence |
|---|---|---|
| AIO budget | **Verified** | `aio-max-nr` = 1048576, persisted in `/etc/sysctl.conf` (`fs.aio-max-nr = 1048576`; reboot survival not tested); `aio-nr` 65536 with only the live node, 167588 with the isolated node also running |
| Isolated TLS node (`scylla-tls-xhost`, Scylla 6.2.3) | **Started** (first attempt; `init - serving`) | listener `192.168.2.3:29042` only (`ss -ltn`); the live `crawler2-scylla-1` was not touched |
| Certificate | **Valid** | CN=NitKit, issuer `crawler2-scylla-ca`, 2026-11-29 → 2027-11-29, IP SAN `127.0.0.1`, **`192.168.2.3`** (plus DNS names that are not relied on); `openssl verify` against `ca.pem` OK; `scylla.key` is 0640, `ca.key` 0600 and both stay on NitKit |
| TLS + auth, local, via the LAN IP, verified CA + hostname/IP check | **Verified** | app role connects; wrong password → `AuthenticationFailed`; no credentials → refused; plaintext client → refused |
| Least privilege | **Verified (local)** | `crawler2_app` has SELECT+MODIFY on the test keyspace only; `CREATE TABLE`/`CREATE KEYSPACE` → `Unauthorized`. The default `cassandra` password on the isolated node was rotated; credentials are in git-ignored `secrets/xhost/creds.env` (0600), never in Git or logs |
| Schema on the isolated node | V001–V010 applied (`status`: up to date) | `crawler2-storage migrate` applies the schema then fails at the MinIO bucket step (no MinIO credentials in that shell, not guessed) |
| Scylla/navigation integration over TLS+auth, inside the compose network (`crawler2_backend`) | **46 passed, 1 skipped** | `RUN_INTEGRATION_TESTS=1 pytest tests/integration/storage/test_navigation.py tests/integration/storage/test_schema.py tests/integration/crawlers/test_navigation_persistence.py` run from `crawler2-app:dev` with `/src` mounted. The same selection from the host shell gives 34 passed + 12 errors: the crawler fixtures need MinIO, which only the compose environment configures |
| `test_tablet_keyspaces_are_flagged` | **Explained; now skips** | a node started with `--options-file` does not inherit `enable_tablets` from `scylla.yaml`, so a bare `CREATE KEYSPACE` has no tablets and the test's premise is absent. The test skips in that case; it still asserts on the live node. The migrator always creates keyspaces with tablets disabled, so this does not affect the schema |
| Cross-machine write/readback from Dhanush-Ubuntu | **Pending — not performed in this session** | needs the client to run on `192.168.2.192`; see the handoff below |
| Firewall | **Not inspected** | reading it needs sudo; no rule was changed. If Dhanush's TCP connect times out the cause is a host firewall (ufw/iptables) on NitKit: allow tcp/29042 from `192.168.2.192` only |

**Handoff to the client host.** Copy **only** `secrets/tls/ca.pem` (public). Credentials for `crawler2_app` (file `secrets/xhost/creds.env` on NitKit) must be moved by the operator over a private channel, not Git.
Client environment: `CRAWLER2_SCYLLA__CONTACT_POINTS=192.168.2.3 CRAWLER2_SCYLLA__PORT=29042 CRAWLER2_SCYLLA__TLS_ENABLED=true CRAWLER2_SCYLLA__TLS_CA_FILE=<ca.pem> CRAWLER2_SCYLLA__KEYSPACE=c2_xhost CRAWLER2_SCYLLA__USERNAME=crawler2_app CRAWLER2_SCYLLA__PASSWORD=<secret>`.
Verify the layers separately: TCP (`nc -vz 192.168.2.3 29042`), then TLS with CA and IP verification, then authentication, then write/readback — the Python driver with `ssl_context.check_hostname=True` covers the last three and reports each failure kind distinctly (the app role can write rows; the keyspace and tables already exist).

### Backup/recovery with TLS + auth (Scylla part)

`crawler2.ops.backup.ScyllaHost` gained an optional `cqlshrc` (CLI `--scylla-cqlshrc`): every cqlsh call then uses `--ssl --cqlshrc <path>`. The cqlshrc lives
inside the container (`[ssl] certfile=…ca.pem validate=true`, `[authentication]`), so no secret is in argv, logs or the backup set; default behaviour is unchanged. cqlsh
reports that credentials in cqlshrc are deprecated; a credentials file is the successor.
Rehearsal on the isolated TLS node (keyspace `crawler2_p4_it`, 14 navigation rows in each of `navigation_by_domain_v2` and `navigation_by_link_v2`):
`crawler2-backup create` → 305 files, `verify_ok: true`; `crawler2-backup restore --keyspace-map crawler2_p4_it=c2_drill_restored` → restored counts 14/14 and an identical
md5 of the full `select *` output (keyspace name stripped). The restore keyspace was dropped afterwards. **Not verified:** the MinIO/object-store half (no credentials), restore
of the live node, and restore of referenced objects. Backup/recovery is therefore verified for Scylla data on an isolated node only.

## Phase 4 closure run (NitKit, 2026-12-01)

Execution host **NitKit** (ASUS TUF F15 FX506HF, i5-11400H, RTX 2050, ~15 GiB), `wlp45s0` = `192.168.29.226/24`, gateway `192.168.29.1`. Client host **Dhanush-Ubuntu**
(ASUS TUF A15 FA506NCR, Ryzen 7 7435HS), `wlp3s0` = `192.168.29.126/24`. Connection model: **direct LAN IPv4 only** — no DNS, mDNS, `.local` or `/etc/hosts` is used or
assumed, and the IPs here are observations of this session, not configuration. After a network change: confirm the new IP, reissue the server certificate with that IP
as an IP SAN, recreate the isolated container bound to it, then update client contact points.

**What changed since 2026-11-30.** The isolated container had exited cleanly and still carried the old `192.168.2.3` port binding, and the server certificate's SAN
(`127.0.0.1`, `192.168.2.3`) did not cover the new address. The container was removed (**volume `scylla-tls-xhost-data` kept**) and recreated through
`LAN_IP=192.168.29.226 deploy/tls/run-isolated-tls-node.sh up`. Only the **server** certificate was reissued, with `deploy/tls/provision-scylla-tls.sh` under the
**existing CA** (`SCYLLA_TLS_NAMES="NitKit,localhost,scylla" SCYLLA_TLS_IPS="127.0.0.1,192.168.29.226"`), so the CA already on the client stayed valid (DER SHA-256
`344ab41aa3b06292dadacd65ec66dfd8b3592f58c37817e8cb6d9d8be552c344`, expires 2031-11-28; Dhanush-Ubuntu confirmed the same fingerprint). The new server certificate runs
2026-12-01 → 2027-12-01 and verifies against the CA; the previous pair is kept in git-ignored `secrets/tls-prev-192.168.2.3/`. Neither `ca.key` nor `scylla.key` left NitKit.

| Level | Result | Evidence |
|---|---|---|
| Listener | **Verified** | `ss -lnt`: `192.168.29.226:29042` only; the live node (`127.0.0.1:19042`), Redis, MinIO and Qdrant stay on loopback. The live node was not touched |
| Firewall | **Inspected, no rule needed** | `sudo nft list ruleset` (UFW not in use): only Docker's tables; the single LAN-facing DNAT is `192.168.29.226:29042 → 172.17.0.2:9042`. The `raw` table drops outside traffic to the other containers' IPs. **No `input` chain / default-deny exists on this host** — accepted for a trusted home LAN, to be tightened (source-restricted allow for the client IP + default deny) on an untrusted network |
| TCP from Dhanush-Ubuntu | **Verified** | `nc -vz -w 5 192.168.29.226 29042` rc=0; ping 0 % loss |
| TLS + auth + least privilege (NitKit side, via the LAN IP, CA + IP SAN verified) | **Verified** | `crawler2_app` connects; SELECT works in `c2_xhost`; `CREATE TABLE`, `CREATE KEYSPACE`, `CREATE ROLE`, `ALTER ROLE … SUPERUSER`, SELECT/MODIFY on `system.roles` and SELECT in `crawler2_it_dev_1` / `crawler2_p4_it` → `Unauthorized`; wrong password and no credentials → `AuthenticationFailed`; plaintext → refused |
| TLS + auth (Dhanush-Ubuntu side) | **Verified (reported by Dhanush-Ubuntu)** | same CA/IP SAN verification, DDL → `Unauthorized`, wrong/no credentials → `AuthenticationFailed`, plaintext → rejected. Its "other keyspace" probes hit missing tables and prove little; the NitKit-side probes above are the evidence for isolation |
| **Cross-machine write/readback through the real repository** | **Verified on both ends** | run `a1c5d825`, 2026-12-01 12:42:02Z, client 192.168.29.126 → server 192.168.29.226:29042, `ScyllaNavigationRepository` into `navigation_by_link_v2` / `_by_domain_v2` / `_by_source_page_v2` / `_blocked_by_domain_v2` of `c2_xhost`. NitKit read the rows independently: `#1` one row after 3 replays (`review_candidate`, confidence 0.4, `external_strict`, `browser`, resume/charged URLs, original `started_at`/`finished_at`, deterministic fallback attempt id); `#2` two rows with distinct attempt ids; `#3` `policy_blocked` + blocked-by-domain row; `#bad` (NaN confidence) no rows; 30 latency rows; domain index 34 rows = 1+2+1+30. `recorded_at` is stored at millisecond precision |
| Scylla storage regression, compose network | **88 passed** | `docker run --network crawler2_backend -v $PWD:/work:ro -e PYTHONPATH=/work -e RUN_INTEGRATION_TESTS=1 … pytest tests/unit/storage tests/integration/storage/test_schema.py tests/integration/storage/test_navigation.py` (52 unit + 36 integration; includes migration checksum/history and navigation validation). The long-running `crawler2-app:dev` image predates these tests (built 2026-11-14), so the repo is overlaid on `PYTHONPATH` instead of rebuilding the running stack |
| AIO | Runtime **verified**; persistent config **present**; reboot persistence **not verified** | `fs.aio-max-nr` = 1048576, `fs.aio-max-nr = 1048576` in `/etc/sysctl.conf:65`; `aio-nr` 204104 with the live and isolated nodes running. No reboot was performed for this |

**Backup and recovery (Scylla + MinIO, isolated).** `scripts/backup/rehearsal.py` now accepts `DRILL_SCYLLA_CONTAINER` and `DRILL_CQLSHRC` (a cqlshrc *inside* the container; no secret in argv) so
the drill can target the TLS+auth node instead of the plaintext dev node; default behaviour is unchanged. Run on 2026-12-01 against `scylla-tls-xhost` (TLS + password auth, `cassandra` admin whose password is
in git-ignored `secrets/xhost/creds.env`) and the dev MinIO using the project's own `.env` credentials, touching only throwaway `c2_drill_*` keyspaces and `c2-drill-*` buckets:
backup 0.6 s, restore 1.4 s; 50/50 rows restored with an identical row hash; 20/20 objects with identical keys and sizes; a flipped byte in a backup file was detected by `verify`
before any restore and the set verified again after repair; a second restore into the populated targets was refused; drill keyspaces and buckets were removed afterwards.
**Still not verified:** restore of the live node, restore of the real evidence buckets, multi-node or RF > 1 recovery, an RTO measurement, and Redis in the drill. This is a single-node rehearsal of the tooling, not a production restore drill.

**Performance (Scylla navigation path).** Same repository, same TLS and role; see [benchmarks.md](../../benchmarks.md) for the full record. Same host (client container → docker bridge → DNAT):
write median 0.57 ms (p95 0.78), `latest` median 0.91 ms (p95 1.24), n=200. Cross-machine over Wi-Fi LAN (reported by Dhanush-Ubuntu, n=30): write median 3.0 ms (p95 8.3), `latest` median 5.3 ms (p95 20.0).
These are different network paths and are not comparable. Both are sequential single-session measurements against a single developer-mode node.

**Limitations that remain.** The live dev node still uses the default `cassandra` role (migration deferred); the isolated node is a throwaway single node (RF 1, developer mode, 2 CPU/2 GiB); the host has no default-deny
input policy; `client` certificate authentication (`require_client_auth`) is not enabled; the server certificate must be reissued on every LAN IP change; the review-candidate `link_kind` is stored but review candidates themselves
are not durable (Crawler-side, in logs and memory only); reboot persistence of the AIO setting is untested; the MinIO half of the drill used the development MinIO, not a production object store.

## Current Phase 5 — service-role model and migrator rehearsal (NitKit, 2026-12-01)

All of this was run on the **isolated** TLS+auth node (`scylla-tls-xhost`) in throwaway keyspaces/roles that were
removed afterwards. **Nothing was changed on the live dev node.**

**Role model** (`deploy/secure/provision-scylla-roles.sh`, secrets from `provision-secrets.sh`). Idempotent; the CQL
carrying passwords goes to cqlsh over stdin from a 0600 cqlshrc that is removed on exit; no secret is printed.

| Role | Rights | Used by |
|---|---|---|
| `admin` | SUPERUSER | operators only; replaces the default `cassandra`, never given to a service |
| `migrator` | SELECT, MODIFY, CREATE, ALTER on the service keyspace | `crawler2-storage migrate` |
| `app` | SELECT, MODIFY on the service keyspace | crawler runtime — no DDL |
| `reader` | SELECT on the service keyspace | read-only consumers (Control Center views) |

Verified by logging in as each role (drill prefix, `c2_xhost`): `admin` can do everything; `migrator` has SELECT/MODIFY/DDL and
**cannot create roles**; `app` has SELECT/MODIFY and **no DDL**; `reader` has SELECT only (MODIFY, DDL and CREATE ROLE are
`Unauthorized`). A second run of the script succeeded, so it is idempotent. The fingerprinter needs its own set on its own keyspace
(`fingerprinter`, which it creates itself); that rehearsal is not done yet.

**Defect found and fixed — migration needed superuser rights.** `Migrator._bootstrap()` always issued `CREATE KEYSPACE IF NOT EXISTS`, and
Scylla checks `CREATE` on *all keyspaces* for that statement even when the keyspace exists, so a keyspace-scoped `migrator` failed with
`Unauthorized`. Now the statement is issued only when the keyspace is absent (`tests/unit/storage/test_migrator_bootstrap.py`). Re-run as a
limited `migrator` against a pre-created keyspace: all 11 migrations applied, status up to date. The keyspace itself is still created by `admin`.

**Accepted limitation — `app` can `TRUNCATE` its tables.** Tested on a live throwaway table: a role with only SELECT+MODIFY ran `TRUNCATE`
successfully (0 rows left). In Scylla `TRUNCATE` is tied to `MODIFY`, so it cannot be withheld without removing write access. A compromised
crawler credential can therefore wipe the tables it can write. Mitigations are organisational, not role-level: backups (see below), one keyspace
per service, no credential sharing, and the destructive-reset workflow staying dashboard-only with fresh authentication and an audit trail.
A creator also owns the tables it creates, so `migrator` can `DROP` the tables it made; that is expected for the DDL role.

**Migration boundary (not executed).** The live node still has no authenticator, authorizer or TLS. Enabling them is a maintenance operation
that needs a restart and explicit approval; the procedure is prepared in the Phase 5 closure notes and is **not run**.

## Live node migration — PREPARED, NOT EXECUTED (requires explicit user approval)

**Nothing here has been run on `crawler2-scylla-1`.** It is a procedure rehearsed end to end on a throwaway node, 2026-12-01 (NitKit).
Executing it restarts the live node twice, changes its authentication and TLS settings and changes every client's configuration, which is
a maintenance operation the user must approve.

### What was rehearsed, and what it showed

Throwaway plaintext, no-auth node (same flags as the live dev node, own volume, own network) → restore of a backup into it as keyspace
`crawler2` → enable auth → create roles → retire the default role → enable TLS → verify → roll back. Source data: the isolated node's
`c2_xhost` (71 tables, 291 backup files, 2.3 MB).

| Step | Measured | Result |
|---|---|---|
| Backup (TLS+auth source) / verify | 2.0 s | 291 files, `verify_ok` true |
| Restore into the plaintext node | 27.6 s | six tables with data match the source by row count and full-table checksum (navigation ×3, review candidates, sightings, schema history) |
| Enable auth (recreate container on the same volume) | ≈ 3.3 s until serving (log-based) | unauthenticated access refused; data intact; default `cassandra/cassandra` still works |
| Create service roles (`provision-scylla-roles.sh`, bootstrap = default role) | seconds | admin, migrator, app, reader as specified; app has no DDL, reader no MODIFY, migrator cannot create roles |
| Retire default role (`ALTER ROLE cassandra WITH LOGIN = false`, run as the new admin) | immediate | `cassandra/cassandra` now `AuthenticationFailed` |
| Enable TLS (recreate on same volume with `scylla-tls-existing-node.yaml`) | ≈ 3.3 s until serving | verified-TLS login as the app role works |
| Full check over TLS | — | role matrix as above; default role, wrong password, no credentials and **plaintext all refused** |
| Data after the whole migration | — | **all six tables byte-identical to before** (same checksum method) |
| Rollback (recreate with the original plaintext flags, same volume) | ≈ 3.4 s | access without credentials again; data identical |

**Two defects found only because this was rehearsed on a dev-style node** (both fixed in the repo):
1. `provision-scylla-roles.sh` assumed cqlsh reaches the node on loopback. A `--cqlshrc` without a `[connection]` section drops the image's
   default host, and the dev image listens on the container address, so the first run failed with *connection refused*. The script now uses
   loopback when it answers, else the container IP (`CQL_HOST` overrides).
2. **`scylla-tls.yaml` cannot be applied to an existing default-config volume.** A node started with `--options-file` does not inherit
   `scylla.yaml`, so tablets are disabled, and a volume that already ran with tablets enabled refuses to start:
   `Feature 'TABLETS' was previously enabled in the cluster but its support is disabled by this node`. For an existing node use
   `deploy/tls/scylla-tls-existing-node.yaml` (adds `enable_tablets: true`). `docker-compose.tls.yml` still references the stock file; it is
   correct for fresh isolated nodes only.

**Limits of the rehearsal.** Tiny data (2.3 MB), so restart times will grow with the commit log and sstable count on the real volume (not
measured); the interruption seen by clients also includes their reconnects. Downtime figures are therefore a lower bound. The rehearsal
used the isolated node's keyspace, not a copy of the live `crawler2` keyspace, so the live keyspace's actual contents were not exercised.
Single node, RF 1; no multi-node or replication behaviour was tested.

### Procedure (when approved)

**Pre-checks.** (1) `fs.aio-max-nr` has headroom (`cat /proc/sys/fs/aio-nr /proc/sys/fs/aio-max-nr`; verified 1048576). (2) A fresh backup exists
and verifies (below). (3) `deploy/secure/provision-secrets.sh` has generated all `scylla_*_password` secrets and `secrets/tls` holds a server
certificate whose IP SAN covers the address clients will use. (4) Every client of the node is identified: the crawler app/workers
(`CRAWLER2_SCYLLA__*`), the Control Center (`control_center/cc/scylla.py`: **no auth or TLS support yet**, so it must be changed or kept off
this node first), the fingerprinter (own keyspace; own roles not yet rehearsed). (5) A maintenance window with the crawler stopped.

**Backup (this takes snapshots on the live node and is part of the approved operation).**
`env/bin/python -m crawler2.ops.cli create <dest> --scylla-container crawler2-scylla-1 --keyspace crawler2 [--bucket <evidence-bucket>…]`
then `… verify <dest>` must report `verify_ok: true`. Keep the set until the migration is verified.

**Phase A — enable authentication (restart #1).** Stop crawler workers. Recreate the Scylla service on the same volume with
`--authenticator PasswordAuthenticator --authorizer CassandraAuthorizer` (the `docker-compose.secure.yml` overlay). Wait for `init - serving`.
Create roles with the default account:
`SECRETS_DIR=secrets ROLE_PREFIX=crawler2_ SCYLLA_CONTAINER=crawler2-scylla-1 KEYSPACE=crawler2 BOOTSTRAP_USER=cassandra BOOTSTRAP_PASSWORD_FILE=<file containing "cassandra"> deploy/secure/provision-scylla-roles.sh`.
Log in as `crawler2_admin`, then `ALTER ROLE cassandra WITH LOGIN = false`. Switch the crawler to `crawler2_app` (secrets env file) and restart it.

**Phase B — enable TLS (restart #2).** Recreate the service with `--options-file` pointing at **`scylla-tls-existing-node.yaml`** (not
`scylla-tls.yaml`), the certificate directory mounted read-only, and the bind/advertise address the clients use. Distribute **only `ca.pem`** to
clients; set `CRAWLER2_SCYLLA__TLS_ENABLED=true` and `CRAWLER2_SCYLLA__TLS_CA_FILE`. Do not copy `scylla.key` or `ca.key`.

**Verification (must all hold before restarting workers):** role matrix (run the check used in the rehearsal: admin/migrator/app/reader);
`cassandra/cassandra`, a wrong password and no credentials refused; a plaintext client refused; `crawler2-storage migrate` as
`crawler2_migrator` reports up to date; row counts and checksums of the tables above equal the pre-migration values; a real crawler write and
read-back as `crawler2_app`.

**Rollback.** Recreate the service on the same volume with the original flags (no authenticator/authorizer, no options file): the rehearsal
returned to credential-free plaintext access in ≈ 3.4 s with identical data. If the volume itself is damaged, restore from the verified backup
into a new volume with `restore --keyspace-map`. Re-point clients back to plaintext.

**Expected interruption:** two restarts of a few seconds each on this data size, plus client reconfiguration and restart; plan the window around
the client changes, not the Scylla restarts. **Risks:** a client left on the old configuration fails to connect; the Control Center cannot
authenticate until changed; the stock `scylla-tls.yaml` would stop the node from starting (use the existing-node variant); `TRUNCATE` stays
possible for the app role (see above); a leaked admin credential is a full compromise, so keep `crawler2_admin` off every service host.

## Certificate and address lifecycle — Current Phase 5 (NitKit, 2026-12-01)

**Problem.** Clients connect by IP (no DNS/mDNS/hosts by design), so the server certificate's **IP SAN must contain the address clients use**, and a
Wi-Fi network change or DHCP renewal silently breaks verification. This already happened once (192.168.2.3 → 192.168.29.226). Verification is
never relaxed to work around it: no `verify=False`, no hostname-check bypass, no plaintext fallback, no trusting an unknown certificate.

| Option | Verdict |
|---|---|
| **Stable address**: a DHCP reservation for the DB host on the router (or a static address) | **Recommended; removes the cause.** Needs a router change, which is yours to authorise |
| **Reissue on change**: `deploy/tls/renew-scylla-server-cert.sh` | Implemented and tested; the fallback whenever the address does change |
| **Detect before clients fail**: `deploy/tls/check-scylla-cert.sh` (expiry, chain, whether the *current* address is in the SAN; exit 0/1/2) | Implemented and tested; run it from cron/systemd |
| Put many addresses/ranges in the SAN, or a wildcard | Rejected: widens what the certificate vouches for and still fails on a new network |
| Replace the CA on every change | Rejected: forces redistribution to every client for no benefit |

**Renewal procedure** (server certificate only; the CA key never leaves this host, the server key is never copied to a client):
1. `deploy/tls/check-scylla-cert.sh --iface <if>` shows the problem (exit 2: "address is NOT in the IP SAN").
2. `deploy/tls/renew-scylla-server-cert.sh --iface <if>` reissues under the **existing CA**, keeps the old pair in `secrets/tls-prev-<timestamp>/` (0700),
   re-verifies chain and SAN, and refuses to proceed if the CA fingerprint would change or no CA exists (it never creates one).
3. Recreate the node **keeping the data volume**: `docker rm -f scylla-tls-xhost && LAN_IP=<new ip> deploy/tls/run-isolated-tls-node.sh up`.
   Never `run-isolated-tls-node.sh down`: it deletes the volume.
4. Tell client hosts the new contact point. Their `ca.pem` stays valid; confirm its SHA-256 (`check-scylla-cert.sh` prints it).

**Validity and rotation.** Server certificate 365 days (reissue earlier than the 30-day warning of the checker); CA 5 years — the current CA expires
2031-11-28. A CA rotation is a coordinated change: generate the new CA, distribute the new `ca.pem` to every client **before** reissuing the server
certificate, keep both CAs trusted during the overlap, then retire the old one. Not rehearsed.

**Monitoring.** A daily timer running `check-scylla-cert.sh --iface <if>` and alerting on a non-zero exit is the minimum; no timer is installed.

**Verified:** the check passes for the real certificate and current address (364 days left, chain OK, 192.168.29.226 in the SAN) and fails with
exit 2 for the old 192.168.2.3; a renewal cycle in a scratch directory with a throwaway CA fixed a simulated address change, left the CA fingerprint identical,
backed up the old pair with mode 0700, refused to create a CA, and rejected a malformed address. **Not verified:** the renewal end to end against the running
isolated node (I did the equivalent steps by hand on 2026-12-01 and it worked), whether Scylla hot-reloads a replaced certificate file without a restart,
and the CA rotation.

## Operational decisions and AIO persistence — Current Phase 5 (NitKit, 2026-12-01)

**Decisions by the user (2026-12-01).** (1) **No stable LAN address is possible**: the developer works from several locations and routers, so
a DHCP reservation is not an option and the **IP will keep changing**. Certificate renewal on address change is therefore the *standing*
procedure, not a fallback: run `deploy/ops/post-boot-check.sh --iface <if>` after every boot or network change (it adds `--fix` to renew and
recreate). Nothing may assume a fixed IP. (2) KDE Connect is not needed on this laptop (omit `--allow-kdeconnect`); the rest of the host firewall
allowlist is **undecided and stays prepared, not applied**. (3) The DNS-rebinding egress proxy was approved (crawler-side build). (4) A NitKit
reboot to test AIO persistence was approved; it turned out not to be needed (below) and was not performed.

**AIO persistence — verified by the boot that already happened.** The machine booted at 15:10:38 on 2026-12-01. `/etc/sysctl.conf` carries
`fs.aio-max-nr = 1048576` (line 65) and was last modified 2026-11-30 02:48, i.e. **before** that boot; `systemd-sysctl.service` ran at 15:10:22 during it;
the runtime value is 1048576 (kernel default and the unconfigured crawler host: 65536); and the journal for that boot shows no later `sysctl` command.
That supersedes "reboot persistence not verified" above. Residual doubt: a manual runtime `sysctl -w` after boot cannot be excluded from the
journal alone, so this is strong indirect evidence, not a controlled before/after. A deliberate reboot would give direct confirmation but ends the
developer's session and stops the dev stack; it is available on request.

**What that boot also showed.** The dev stack (`restart: unless-stopped`) came back on its own and healthy; **`scylla-tls-xhost` did not** (`restart: no`),
which is the "TLS service did not restart after shutdown" symptom. This is deliberate: the container binds to one LAN IP that can change, so a restart
policy would loop on a stale address. `deploy/ops/post-boot-check.sh` reports it (exit 1) and `--fix` renews the certificate if the address changed
and recreates only the container (the data volume is never removed; it refuses if the volume is missing). Tested 2026-12-01 by stopping the node:
flagged, recreated and serving in 4 s, and the data was unchanged (307 navigation rows, 5 review candidates).

## Backup and restore — Current Phase 5 results (NitKit, 2026-12-01)

Isolated TLS+auth node plus the dev MinIO, same host, throwaway targets only; the live node and real evidence buckets were not touched. Raw numbers:
`benchmarks/p2-storage/results/backup-restore-2026-12-01-nitkit.json`; index row in [benchmarks.md](../../benchmarks.md).

| Check | Result |
|---|---|
| Scaled drill: 3000 rows + 202 objects (209.7 MB random data, 200 × 1 MiB), `scripts/backup/rehearsal.py` with `DRILL_ROWS/OBJECTS/OBJECT_BYTES` | backup 1.9 s, restore 3.7 s; rows and objects identical; a flipped byte was caught by `verify` before restore and the set verified again after repair; a second restore into the populated targets was refused |
| Real `c2_xhost` (71 tables, 291 files, 2.3 MB) restored into a new keyspace | backup 1.9 s; restore **27.6 s and 39.1 s** in two runs; row counts equal the source (307 / 307 / 5 / 5 / 11) |
| **Application access after restore** | `crawler2_app` (SELECT+MODIFY granted on the restored keyspace) read the restored rows over verified TLS, wrote and read back a new review candidate, and `CREATE TABLE` was `Unauthorized` |
| Earlier rehearsal (migration procedure) | full-table checksums of six data tables identical before and after restore, after enabling auth + TLS, and after rollback |

**Restore time is not data-bound at this size.** The 28–39 s for the real keyspace is mostly creating 71 tables from the schema; the 210 MB of objects restored in
3.7 s. Treat the figure as a lower bound that will grow with data and with the commit log, and note the 11 s spread between two identical runs. No recovery-time
objective was set or checked.

**Reporting defect fixed.** The per-table number `crawler2-backup restore` printed (e.g. `20`) is the count of **SSTable component files** loaded, not rows; it read
like a row count. The CLI now labels it `sstable_files_loaded` and the function documents the unit. Verify a restore by row counts or checksums, never by that number.

**Not verified:** restore of the live node or of the real evidence buckets; recovery with multiple nodes or RF > 1; Redis backup/restore; a recovery-time target; restore
onto the *same* keyspace name (the tool refuses it by design, so a disaster-recovery restore means a new name or a fresh node, as in the migration rehearsal);
a production object store (MinIO here is the development instance).
