# Security model and residual risks

> The measurement scripts and result files named below were removed from the repository with the benchmark folders; the figures are kept as recorded.

Scope: what the P14 groundwork protects, how that was tested, and what it does **not** protect.
Nothing here is a claim of production security: the topology it would protect does not exist yet.

## 1. Server-side request forgery (SSRF) and DNS rebinding

One implementation, `crawler2/core/netguard.py` (the P8 guard, generalised; `media/ssrf.py` re-exports it).

| Path | Protection | Strength |
|---|---|---|
| HTTP page fetch (`HttpFetcher`, default) | `GuardedTransport` → `PinnedTransport`: the TCP connect resolves the host, validates **every** answer and connects to a validated address. URL/`Host`/SNI/certificate name stay the hostname. Each redirect hop is a new request through the guard. | **Pinned** — DNS rebinding between check and connect is impossible |
| Media probe, media hash (P8) | Same classes (`media.probe.guarded`); the pre-check runs first for a fast typed error | Pinned by default; tests inject mock inner transports (pre-check only) |
| Tor / any proxied fetch | Name is resolved by the proxy, so locally: scheme, userinfo-free literal IPs in **every spelling** (`2130706433`, `0x7f.1`, `0177.0.0.1`, `127.1`, IPv6, IPv4-mapped), internal names (`localhost`, `*.local`, `*.internal`, metadata hosts) are refused on every hop | **Literal/name check only** — a public-looking name that the exit resolves to an internal address is *not* caught locally (Tor exits do not route to your LAN, but this is reliance, not control) |
| Browser (Chromium via Playwright) | Every request, **including redirects, sub-resources and WebSockets**, passes `_PageObserver.destination_ok` (`page.route` + `page.route_web_socket`): scheme allow-list (`data:`, `blob:`, `about:` stay in-process), resolution and the same address rules | **Check at request time; pinned by the egress proxy (§1.1) when `egress_guard` is on (default)**; otherwise Chromium resolves again when it connects (residual TOCTOU, R-1). With a proxy configured only literals/internal names are checked (as Tor) |
| Fingerprinter acquirer (`fp:acquisition`) | `PinnedHTTPAdapter` mounted on the `requests` session the acquirer creates (resolve → validate → connect to the validated address; SNI/Host unchanged) | **Pinned** for the acquirer's own session; a caller-supplied `requests.Session` is untouched (the old check-then-resolve window remains for it) |
| Other outbound clients | `filtering/cli.py` (rule lists from an operator-configured URL, redirects followed), search adapters (fixed engines), health probes (configured hosts), `diagnostics` | **Not guarded** (R-2): operator-supplied destinations, not crawled content. Listed so nobody assumes they are |

Cost: the per-request pre-check resolves the name once more than the pinned connect does (one extra DNS lookup per
request; the pre-check gives a fast typed refusal and is kept as defence in depth).

Refused destinations: loopback, private (RFC 1918 and ULA), link-local (incl. `169.254.169.254` cloud
metadata), unspecified, multicast, reserved, `100.64.0.0/10`, IPv4-mapped IPv6 of any of these, any scheme
but http/https (`file:`, `gopher:`, `ftp:`…), unix sockets. **One unsafe record among several rejects the
host.** The result is `Outcome.UNSAFE_DESTINATION` (typed, final, recorded as a connection failure, never
retried) and the `UnsafeDestinationError` kind for the media path; both are counted
(`fetch_attempts_total{outcome="unsafe_destination"}`, `media_ssrf_rejections_total`) and alerted (`info`).

**Exemption list.** `ssrf_allowed_networks` (page fetch: `workers.fetch.*`; media: `media.*`) exists for
fixtures. With `environment=prod` the process **refuses to start** if either is non-empty
(`Settings._check_consistency`). Dev/test fixtures set `127.0.0.0/8`.

Tests: `tests/unit/crawlers/test_ssrf_pagefetch.py` (77: literal spellings, hostile redirects, DNS answer
that flips between check and connect against a real loopback server that must never see the request, mixed
answers, proxy path, prod refusal), `tests/unit/media/test_ssrf.py` (P8 suite, passes unchanged),
`tests/contract/crawlers/test_browser_ssrf.py` (real Chromium: loopback navigation refused, same page loads
when exempt), `fp:tests/test_acquisition_rebinding.py`.

Residual risks: **R-1** browser TOCTOU (a hostile DNS server can answer public to the route check and
internal to Chromium); *closed by the validating egress proxy, see §1.1, when `browser_engine.egress_guard` is on (default)*. **R-2** unguarded operator-configured
clients. **R-3** Tor: exit-side resolution. **R-4** HTTP/2 is not enabled, so no connection coalescing
across hostnames; if it is ever enabled the pinned pool must be re-reviewed.

### 1.1 Phase 5: closing R-1 (browser TOCTOU) — IMPLEMENTED 2026-12-01 (design, review and results below)

Status 2026-12-01, Dhanush-Ubuntu. Section order: measured gap (spike), options, design, NitKit's review, then the
implementation record at the end. The spike `python -I benchmarks/p5-security/rebind_spike.py` keeps case A as the
**unguarded negative control** (it reproduces the original gap: 1 request reaches the server).

**What was measured.** The direct HTTP path (`PinnedTransport`) and the media probe/hash path (same
`netguard`) are already pinned: they validate every resolved answer and connect to that validated address,
so they are not affected. The browser path is. In `BrowserFetcher` the route handler calls
`destination_ok` (resolve + check) and then `route.fetch(...)`, which Playwright performs outside Chromium's resolver (inferred: a Chromium `--host-resolver-rules`
mapping did not affect a routed request in the spike, which instead failed with a network error) and which
resolves the name again.
Neither lookup is tied to the other. Spike case A: with a name the app's resolver approves as a public
address but that really resolves to loopback (`localhost`, nothing internal approved), the browser fetched
the loopback server and returned its body (`outcome=ok`, 1 request seen by the server). So R-1 is a real,
reproducible gap in the current browser path, and it covers redirects, sub-resources and popups alike
because they all go through the same route handler. (A hostile DNS server is not needed to show it; this is
the same check-versus-connect divergence with the DNS server replaced by the system resolver.)
Spike run without a real rebinding DNS server: a root-free harness could not be built here (user namespaces
are blocked by AppArmor on this host), so the browser negative control uses the check-vs-connect divergence
above, not a DNS server that flips its answers.

**Options considered.**

| Option | Guarantee | Verdict |
|---|---|---|
| A. Re-resolve in the app and rewrite the URL to the validated IP | Breaks TLS SNI/cert name, `Host`, cookies, CORS | Rejected |
| B. Chromium `--host-resolver-rules` | Launch-time static mapping only; cannot follow per-navigation answers; does not govern the driver's `route.fetch` | Rejected |
| C. **Validating egress proxy** for the browser (and its driver) | One component resolves, validates **every** answer and connects to a validated address (the same rule as `PinnedNetworkBackend`); the browser never makes its own connection | **Recommended** |
| D. OS/container egress deny (nftables, Docker `DOCKER-USER`, systemd `IPAddressDeny`) | Kernel enforces "no private/loopback/link-local destinations" regardless of the app | Defence in depth; needs privileges; see §4. Not applied without an access/rollback plan |
| E. Tor/SOCKS path | The exit resolves the name | Out of scope (R-3), documented |

**Recommended design (option C).**

* A small in-process asyncio HTTP/CONNECT proxy owned by the browser pool, bound to `127.0.0.1` on an ephemeral
  port with a per-launch random credential. Chromium is launched with `proxy=…`.
* For each request it resolves via `netguard.validate_destination` (same address rules and the same
  `ssrf_allowed_networks` exemption as everywhere else, so FilmHub keeps working) and connects to the
  validated address; CONNECT tunnels are spliced after that connect. TLS still terminates in Chromium against the
  hostname, so certificate and SNI behaviour are unchanged.
* **Guarantee statement:** the socket that carries a browser or driver request is opened by the proxy to an
  address it validated in the same step; there is no second, independent resolution after validation. The app's
  existing route-time check stays as a first layer (and keeps strict-mode policy decisions), but the proxy is
  authoritative.
* `BrowserFetcher` currently treats any configured proxy as "the proxy resolves names → literals only"
  (`_proxied`). That branch must distinguish an external proxy (Tor, unchanged) from the validating egress guard.
* Chromium specifics that must be handled and tested, not assumed: implicit proxy bypass for loopback
  (`--proxy-bypass-list=<-loopback>`), QUIC (`--disable-quic`), WebRTC UDP
  (`--force-webrtc-ip-handling-policy=disable_non_proxied_udp`), DNS prefetch (`--dns-prefetch-disable`), WebSockets,
  downloads, popups/new tabs, service workers, and `route.fetch` (in the spike a proxied request reached the proxy as
  `CONNECT`; which component issued it, Chromium or the driver, was not separately established and must be proven by
  the regression tests).
* Cost to measure before adoption: one extra local hop per request (Phase 4 baseline: non-strict median 249 ms,
  strict 253 ms, 5 requests per fetch, Chromium RSS ≈ 540 MB).

**Acceptance tests to build with the implementation.**

1. Proxy unit tests with an injected resolver that alternates (approved, then internal): the connected address
   equals the validated address; an unsafe answer is refused and never connected; CONNECT and plain HTTP; IPv6;
   mapped/legacy literals.
2. Real-Chromium regression tests, receiving server request log must be empty for a rejected destination, over
   each path: main frame, redirect hop, sub-resource, popup/new tab, download, JS `fetch()`, WebSocket.
3. The spike's case A flipped: same setup, `evil_hits == 0`.
4. Approved FilmHub access (exempt `/32`) still succeeds in strict and non-strict mode.
5. Optional upgrade: a real rebinding DNS server (needs either `sudo` to bind port 53 or enabling unprivileged user
   namespaces) to replace the check-vs-connect simulation.

**Review by NitKit (Scylla-side), 2026-12-01 — accepted; these become acceptance criteria.**

* a) The proxy connects only to the validated IP literal and never re-resolves after validation; every answer is validated
  (a name with a public A and a loopback AAAA must not be raceable by happy-eyeballs); no cross-request DNS cache;
  pin per connection.
* b) `route.fetch` is the weak point: either prove with a rejected-destination test (empty server log) that it goes
  through the proxy, or stop using it for allowed requests and let Chromium fetch via the proxy with `route.continue_()`
  (the handler re-fires per redirect hop, so per-hop checks survive). Prefer `continue_()` if the response-body
  inspection that `route.fetch` provides is not essential.
* c) Fail closed: kill the proxy mid-run — every request must fail and none may reach a server directly; explicit
  proxy for all schemes; no auto-detect/PAC; `--no-proxy-server` must never appear.
* d) Loopback bypass: set `<-loopback>` and test explicit `http://127.0.0.1:<port>/`, `http://[::1]/` and
  `http://localhost/` navigations.
* e) Service workers are not intercepted by Playwright routes: create contexts with `service_workers="block"`, and test it.
* f) WebSockets (`ws://` upgrade through an HTTP proxy is a plain GET with Upgrade; `wss://` is CONNECT) and downloads
  must be handled and tested explicitly.
* g) Handler schemes restricted to http/https (`data:`, `blob:`, `file:`, `ftp:`, `chrome:`, `about:` other than
  `about:blank` refused).
* h) Optional destination-port allowlist in the proxy (80/443 plus ports of exempt ranges) so services such as 6379 on an
  approved host are not reachable.
* i) Strict-mode policy stays in the app and the SSRF decision in the proxy, via one shared `netguard` function so the two
  cannot drift.
* j) Before adoption measure median **and p95**, with 4 concurrent contexts (a single asyncio proxy could serialise).
* k) The injected alternating resolver in unit test 1 is the deterministic gate; a real rebinding DNS server stays an
  optional bonus.

**Implementation record (2026-12-01).** User approval: given the same day. Code: `crawler2/core/egress_proxy.py`
(`EgressProxy`), `BrowserSettings.egress_guard` (default **on**; off automatically when an external `proxy`/Tor is
set; `egress_guard=true` together with `proxy` is a configuration error; env
`CRAWLER2_WORKERS__BROWSER_ENGINE__EGRESS_GUARD=false` restores the pre-Phase-5 path), `BrowserPool`/`BrowserFetcher`
wiring. The proxy runs in-process on `127.0.0.1:<ephemeral>` with a per-instance credential; Chromium is launched with
an explicit proxy, `bypass="<-loopback>"` (loopback goes through the guard too), `--disable-quic`,
`--dns-prefetch-disable`, `--force-webrtc-ip-handling-policy=disable_non_proxied_udp`; service workers were already
blocked (`service_workers="block"`). The proxy resolves with its own resolver (`default_resolver`), distinct from the
app-side route check, so the two cannot be the same lookup. How the guarantee holds: one resolution per connection,
every answer validated (one unsafe record rejects the host), connection only to a validated IP literal, no DNS cache,
ports 80/443 unless the validated address is inside an exempt network, only `CONNECT` and absolute-form `http://`
(everything else 403/400), forced `Connection: close` for plain HTTP (one exchange per connection), 407 without the
credential.

Results (Dhanush-Ubuntu, crawler `HEAD` of this commit):

* Proxy unit tests `tests/unit/crawlers/test_egress_proxy.py` (10): a resolver that answers an exempt address once and
  an internal one afterwards — the connection goes to the first, validated address, the resolver is called exactly
  once per request, the "rebound" answer on the next request is refused with **zero** connections to the internal
  listener; a mixed answer (one exempt + one internal) rejects the host with zero connections; internal/legacy-literal
  names refused; port policy; credential; origin-form rewrite and `Connection: close`; scheme/malformed refusals;
  `Upgrade` spliced; stopped proxy refuses.
* Real Chromium `tests/contract/crawlers/test_browser_egress_guard.py` (15): approved access works; for **main-frame
  redirect, redirect chain, sub-resources (css/js/img/iframe), JS `fetch`/XHR, popup, new tab, download, meta-refresh**
  the evil (non-exempt loopback) listener accepted **zero** connections and the proxy counted a rejection;
  `localhost`, `127.0.0.1` and `[::1]` navigations are not a bypass; killing the proxy mid-run makes every request
  fail with nothing reaching the server directly; the browser command line has an explicit proxy, `<-loopback>`, no
  `--no-proxy-server`/PAC/auto-detect, QUIC and WebRTC-UDP restrictions. **`route.fetch` (review point b) goes through
  the proxy:** in the spike, the app check approved the name and the proxy rejected its own resolution.
* **Negative control** (same tests with `egress_guard=False`): the evil listener *was* hit for main-frame redirect,
  redirect chain, sub-resources, JS fetch, popup, new tab, download, meta-refresh and `localhost` navigation (9
  failures). `ws://` and literal `127.0.0.1`/`[::1]` pass either way because the app-side scheme/literal checks already
  refuse them (a stricter layer, not the proxy).
* Existing suites with the guard on by default: browser contract tier 109 passed (22 not-applicable skips), full crawler
  tier `scripts/test-crawlers.sh` 149 passed, 23 skipped; default suite 1317 passed, 277 skipped; ruff, format, mypy
  (357 files) clean.
* Cost (`benchmarks/p4-fetch/phase4_browser_bench.py --egress-guard off|auto`, 60 sequential samples after 3 warm-ups,
  4 contexts, same local fixture, `benchmarks/p5-security/results/egress-guard-*-2026-12-01-dhanush-ubuntu.json`):
  non-strict median 249.9 → 252.8 ms (+2.9, +1.2 %), p95 257.9 → 260.3; strict median 253.3 → 257.1 ms (+3.8), p95
  263.2 → 265.8; Chromium RSS ≈ 546 → 545 MB (unchanged); 32-fetch burst over 4 contexts: 14.75 → 14.45 fetches/s
  (−2 %), burst-latency p95 2077 → 2094 ms (these are queueing latencies of a 32-request burst, not unloaded
  latencies). The single asyncio proxy did not visibly serialise this workload. One run on one machine.

**Not claimed / still open.** A real DNS server that flips its answers was not used (the injected alternating resolver is
the deterministic gate; the browser tests use the check-versus-connect divergence through `localhost`). Tor exit-side
resolution (R-3), operator-configured clients (R-2) and a compromised host are not covered. A per-fetch hostname
pin of HTTP/2 or QUIC connection reuse is not applicable here (QUIC is disabled; HTTP/2 coalescing across hostnames is
a recorded risk, R-4). The proxy is in-process: a process that is already compromised can bypass it. Option D (OS or
container egress deny) remains complementary and is a privileged, potentially locking change; the host firewall
allowlist is prepared (NitKit, `deploy/firewall/`) and **not applied** by the user's decision. R-1 is closed for the
browser path **when `egress_guard` is on** (the default); it stays open where it is turned off.

## 2. Secrets, authentication, least privilege

| Item | State | How verified |
|---|---|---|
| Production startup refuses missing/placeholder credentials (`environment=prod`: Redis password, Scylla user+password, MinIO service key not root-looking, secret ≥ 16 chars) | **Implemented** | `test_ssrf_pagefetch.py::test_production_refuses_*` |
| Redis ACL (`default` user off; `crawler2` app, `monitor` read-only, `operator` break-glass) | **Implemented; tested on a throwaway Redis**: app user cannot `FLUSHALL/KEYS/CONFIG/ACL/SHUTDOWN`, monitor cannot write, anonymous gets `NOAUTH`; the whole **frontier integration suite (53 tests, Lua scripts included)** and 37 storage/media/evidence/feedback integration tests pass as the `crawler2` user | `deploy/secure/redis.acl.template`; commands in [validation.md](validation.md) §3 |
| Redis username in the app (`redis.username`) | **Added** (was password-only) | same runs |
| MinIO least privilege (service user: get/put/list on named buckets; no delete, no bucket create, no admin) | **Implemented; tested against the dev MinIO**: put/get/list own bucket OK; list/put other bucket, delete, create bucket → 403 | `deploy/secure/provision-minio.sh` |
| Scylla roles (`PasswordAuthenticator`, app role with SELECT/MODIFY only) | **Configured, NOT tested here**: the host's AIO budget is exhausted by the running dev Scylla, so a second Scylla cannot start, and enabling auth on the shared dev node would disrupt it. The driver auth path (`PlainTextAuthProvider`) is existing code | `docker-compose.secure.yml` (flags), roles in §2.1 |
| Secret generation, never printed | `deploy/secure/provision-secrets.sh` (0600 files in a git-ignored `secrets/`; `--rotate`) | run during this sprint; `docker compose … config` valid; secured Redis container healthy |
| Rotation | Procedure in §2.2; **no rotation drill performed** | — |
| Repository secret scan | Regex scan of tracked files: nothing but AWS's published SigV4 example key in a unit test | one-off, not in CI |
| Dependency audit | `uv audit`: 2 advisories on `certifi 2026.7.22` → upgraded to 2026.10.19 (lock + exports regenerated); re-audit clean | `uv audit --frozen` |
| Container/image scanning | **Not done** (no scanner installed; policy undecided, OD-P14-7) | — |

### 2.1 Scylla roles (to run once, after enabling the authenticator)
```
cqlsh -u cassandra -p cassandra -e "ALTER ROLE cassandra WITH PASSWORD='<admin password>';
  CREATE ROLE crawler2_app WITH PASSWORD='<app password>' AND LOGIN=true;
  GRANT SELECT ON KEYSPACE crawler2 TO crawler2_app;  GRANT MODIFY ON KEYSPACE crawler2 TO crawler2_app;"
```
Migrations (`crawler2-storage migrate`) run as an administrative role, never as `crawler2_app`.
LWT needs only SELECT+MODIFY. The fingerprinter gets its own role on its own keyspace.

### 2.2 Rotation
1. `deploy/secure/provision-secrets.sh --rotate` (new files; old values are gone).
2. Redis: re-render `redis.acl`, `ACL LOAD` as `operator`; MinIO: `mc admin user add` with the new secret.
3. Roll the new `crawler2.secrets.env` to each host and restart roles one at a time (`systemctl restart crawler2-role@…`);
   consumers are idempotent, so a restart is safe.

## 3. Evidence artefact safety
* Reports are static HTML with every crawled value escaped and no script, remote resource, iframe or
  `url(http…)` (`tests/unit/evidence/test_package.py`: titles and campaign names, **plus (P14) a poisoned-every-field render and a
  "no remote content" test**). URLs in evidence are redacted of tokens/signatures (existing tests).
* Not built (ADR-005 open, no policy invented): object lock/WORM, retention, personal-data redaction,
  RFC 3161 timestamps/signatures. The evidence bucket has **no** access control beyond §2's service user.

## 4. Network isolation and egress
* `deploy/systemd/crawler2-role@worker-browser.service.d/isolation.conf.example` (and `…worker-tor…`):
  `IPAddressDeny` for RFC 1918/ULA/link-local/loopback with `IPAddressAllow` only for Redis/Scylla/MinIO —
  which closes R-1 for browser/Tor hosts *when applied to system units as root*. **Not exercised here**
  (needs root and real addresses). The compose stack has one flat network; `docker-compose.secure.yml`
  only removes host port publishing.
* No Tor service is defined anywhere in the repository (`tor.py` resolves a proxy only). Tor egress policy is an
  operator decision (OD-P14-8).

## 5. TLS and inter-service authentication
**Absent.** Redis, Scylla, MinIO client traffic and the crawler2↔fingerprinter contract (shared Redis
streams) are plaintext inside the trust boundary. Required for a multi-host deployment across an untrusted
network; not designed or built in this sprint (OD-P14-9). `/metrics` is unauthenticated (§ observability).

### Redis ACL — Current Phase 5 tightening (NitKit draft, 2026-12-01)

`deploy/secure/redis.acl.template` previously gave `crawler2` every key (`~*`) and `+@all -@dangerous -@admin`. It is now an **explicit
command allowlist** (`-@all`, then only the commands seen in the Dhanush-Ubuntu capture of the frontier, crawler, feedback, m1 and
stream-retention suites) restricted to `~<namespace>:fr:*` and `~<events prefix>*`. `provision-secrets.sh` renders both prefixes from
`REDIS_NAMESPACE` (default `crawler2`) and `EVENTS_STREAM_PREFIX` (default `events:`); they **must equal** `redis.namespace` and
`events.stream_prefix` or the app is denied. The `monitor` user is limited to the same key patterns and stays read-only.

Verified on a throwaway `redis:7.4.2-alpine` (no published port, `--network none`, rendered secrets removed afterwards): in-namespace
ZADD/HSET/SADD/XADD/INCR/UNLINK/TIME/SCAN work; `SCRIPT LOAD` + `EVALSHA` on an in-namespace key works; an out-of-namespace key, `KEYS`,
`FLUSHALL`, `FLUSHDB`, `CONFIG`, `ACL` and `SHUTDOWN` are `NOPERM`; **Lua runs with the caller's permissions**, so a script touching an
undeclared out-of-namespace key or calling `FLUSHALL` fails with `ACL failure in script`; the `default` user and a wrong password are
refused; `monitor` can read in-namespace keys but not write or read outside them; all of it survived a restart (ACL file loaded at start).

**Zero-denial run (Dhanush-Ubuntu, throwaway Redis, fa24ec8).** Command sufficiency: the frontier, crawler, feedback, m1 and stream-retention
suites ran as the restricted user (key patterns widened to `~*` for that part only, because the suites use per-test namespaces): 92 passed,
1 skipped, and the only ACL LOG entry was `client|setinfo` (redis-py sends it on every connect). Key sufficiency: the production
`RedisFrontier`, `RedisStreamPublisher` and `RedisStreamReader` driven with the real default prefixes under the tight patterns produced the
same single denial and created keys only under `crawler2:fr:*` and `events:*`. That script is a smoke test, not a long-running worker.
**Resulting changes:** `+client|setinfo` added (app and monitor); `+scan` **removed** from the app user — its only callers are
`Frontier.clear()` and `Frontier.audit()`, used by benchmarks and operators, never by a worker (operator user keeps it); `+memory|usage` **kept**
— the stream publisher calls it before every batch to enforce the retention budget.

**Not yet verified / open:** a real long-running worker/admission pair and heartbeat endurance under the restricted user. `EVAL` is
deliberately not allowed (the client uses `EVALSHA`). **Limits:** ACLs do not filter `SCAN` for users that hold it; they do not replace network
isolation (Redis stays on loopback or a private network); and `operator` remains an unrestricted break-glass user that no service may hold.

### Redis ACL for the Fingerprinter V2 (Dhanush-Ubuntu, 2026-12-02)

The Fingerprinter V2 gets its own user `fingerprinter` (template line in `redis.acl.template`, password in `secrets/fingerprinter.redis.env`
rendered by `provision-secrets.sh`). It shares the `events:` prefix only through five named streams and owns the `fp:` prefix. An earlier
draft of this section said V2 uses PUBLISH and KEYS: **it does not** (checked in source and by the command capture; neither appears).

* **Scope:** `~fp:*`; read/write on `events:representation.ready.v1`, `encode.failed.v1`, `target.registered.v1`, `target.retired.v1`,
  `match.found.v1`; **read-only** on `events:encode.requested.v1` (crawler2's stream: V2 must not write or trim it); `resetchannels`.
* **Commands (22, `-@all` first):** `client|setinfo del evalsha exec exists get memory|usage multi pexpire script|load set time xadd
  xinfo|groups xinfo|stream xlen xpending xrange xtrim zadd zcard zpopmin`. `xpending` is in `publish.py` but no test reaches it, so it is
  **static, not observed**.
* **Method:** discovery run with broad commands and scoped keys (the whole V2 suite: 210 passed, 2 skipped, 6 deselected; `test_precision_tp3`
  excluded because it needs a precision corpus) and the commands taken from `INFO commandstats`; then an enforcement run as the real
  allowlist plus the grants only tests need (`scan xack xdel xgroup|create xreadgroup`, which V2 source never calls): same 210 passed with
  **0 ACL denials**. A production-only run (no test grants) fails 45 tests, all explained: tests that play crawler2 write to its intake
  stream, which V2 correctly cannot.
* **Negative controls (all denied):** FLUSHALL, FLUSHDB, KEYS, CONFIG, ACL, DEBUG (via ACL DRYRUN), keys outside `fp:`, writes and trims of
  crawler2's intake stream and of crawler2's frontier keys. The `default` user is refused; a password **without** a username authenticates
  nothing, so there is no silent fallback to a wider account.
* **Dependency:** V2 can only log in as a named user with the `fp/credential-support` change (`RedisConfig.username`). That branch was
  reviewed by running its code from a separate clone; **it is not merged**, and `main` of the Fingerprinter cannot use this user yet.
* **Evidence:** `benchmarks/p5-redis-acl/evidence/fp-v2-20261202T110746Z.json` (Redis 7.4.2-alpine, crawler2 71b9810, Fingerprinter f41c9d3).
  One earlier run had a single unexplained transient in `test_targets` with no ACL denial; it passed 10/10 in isolation and 0 failures
  occurred in either full run above. It is recorded, not explained.
* **Limit:** a throwaway Redis, not a long-running production deployment; the Fingerprinter's own matching workload at scale is untested here.

### Egress proxy — independent verification and review (NitKit, 2026-12-01, on 6229a14)

Re-run on NitKit (i5-11400H, real Chromium 151.0.7922.34 / revision 1234), not taken from the implementer's report: ruff, format, mypy (357 files) clean;
`test_egress_proxy.py` 10 passed; `test_browser_egress_guard.py` 15 passed with real Chromium; full crawler tier 149 passed / 23 skipped; default
suite 1317 passed / 277 skipped.

**Negative control (run by NitKit).** The same 15 real-Chromium tests with `egress_guard=False` in a scratch copy: **13 failed, 2 passed**, including all
nine "rejected destination receives zero connections" paths (redirect, redirect chain, sub-resource, JS fetch, popup, new tab, download, WebSocket,
meta-refresh). So the zero-connection assertions can fail, and the guard is what closes the gap. (The implementer measured 9 failures; the extra four are the
stats and fail-closed assertions that also need the guard.)

**Adversarial probe of the proxy itself (NitKit).** A listener on loopback counted connections while `EgressProxy` (port policy widened to the listener's
port so only the *address* check decides) received 30 crafted requests: `127.0.0.1`, `localhost` (+ trailing dot, upper case), `127.1`, decimal
`2130706433`, hex `0x7f000001`, octal `0177.0.0.1`, zero-padded, `[::1]`, `[::ffff:127.0.0.1]`, `[::ffff:7f00:1]`, `0.0.0.0`, `[::]`, `169.254.169.254`, RFC 1918
and 100.64/10, `[fe80::1]`, `[fd00::1]`, `127.0.0.1.nip.io` (a real public name that resolves to loopback), absolute-form URLs with userinfo / fragment /
backslash tricks, plus protocol abuse (no credentials → 407, CONNECT without a port → 400, https/ftp/origin-form → 403, garbage → 400).
**All refused; the listener received 0 connections.**

**Review conclusion.** The guarantee holds as stated: one resolution per connection, every answer validated, connection to a validated IP literal only, no
cache, per-instance credential passed through Playwright (not the command line), fail-closed when the proxy is gone. Residual points, none blocking:
(1) there is no cap on concurrent proxy connections or total head bytes per connection beyond Chromium's own limits (low risk: loopback + credential);
(2) `egress_guard=False`, and the automatic off-switch when an external proxy/Tor is configured, restore the unpinned behaviour by design (R-3 stays open);
(3) the cost figures (+1.2 % median, p95 within 3 ms, RSS unchanged) are the implementer's single run and were **not** re-measured here;
(4) a real flipping DNS server was not used by anyone; the injected alternating resolver is the evidence, plus `nip.io` as a real name that resolves to loopback.
