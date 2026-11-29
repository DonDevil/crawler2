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

**Status: Blocked** (administrator action required). Cross-machine write/readback: **Not tested**.
