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
