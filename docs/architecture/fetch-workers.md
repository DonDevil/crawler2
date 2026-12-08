# Fetch layer & worker pools (current state)

Workers turn frontier claims into **attempt facts**. One runtime runs
every pool; a pool is an execution queue plus a pluggable `Fetcher`.
Full design, measurements and exit gates:
[P4 phase document](../phases/p04-fetch-workers/p4-fetch-layer-worker-pools.md).
Decisions: [ADR-017](../adr/ADR-017-fetch-runtime-boundary.md) (boundary,
outcomes, frontier mapping), [ADR-018](../adr/ADR-018-fetch-engine-retention.md)
(httpx + Playwright; Scrapling and Selenium dropped).

```
 P3 frontier ── claim(queue) ──► WorkerRuntime (one per pool process)
      ▲                              │ health gate · run_with_heartbeat · hard deadline
      │                              ▼
      │                    Fetcher.fetch(FetchRequest) ── one attempt, no retries
      │                      http  : HttpFetcher  (httpx, manual redirects, bounded decode, media probe)
      │                      tor   : TorFetcher   (same, over socks5h)
      │                      browser: BrowserFetcher (Playwright pool, interception hook → P6)
      │                              ▼
      │                        FetchResult (outcome = fact)
      │                              │ decide(): static default profile (P7 replaces escalation)
      │                              ▼
      │                    Recorder: MinIO snapshot → W4 PageObservation + page.observed
      │                              W1 FetchAttempt + fetch.completed (outbox); W5 validators in
      └── complete | fail(reason, next_queue) | defer ◄──┘
```

## Pools

| Pool | Queue | Fetcher | Capability | Default slots/process |
|---|---|---|---|---|
| `http` | `http` | `HttpFetcher` | `http` | 32 |
| `browser` | `browser` | `BrowserFetcher` | `browser` | 2 pages (2 contexts × 1) |
| `tor` | `tor` | `TorFetcher` | `tor_http` | 8 |

`crawler2-worker --pool <pool>` runs one pool; `workers.<pool>.processes`
starts several. The `selenium` queue exists (ADR-015) but has no pool.
Local capacity never bypasses P3 domain politeness.

## Guarantees

- One frontier attempt = one fetch execution; capability changes are
  `fail(next_queue)` and consume the same budget. No fetcher retries.
- Media is probed, never downloaded: at most `media_probe_bytes` (64 KiB)
  of a media body are read (`Range` when the URL looks like media).
- No page body above `max_body_bytes` (5 MiB decoded) is kept;
  decompression is bounded (bomb-safe); `total_timeout_s` bounds
  slowloris servers.
- Only a probe-confirmed local outage, an unavailable fetcher/proxy,
  storage failure or shutdown defers (attempt refunded); everything else
  is charged to the task.
- A dead browser is replaced without stopping the worker; contexts and
  browsers are recycled by page count and RSS.
- Fetchers never touch Redis, Scylla, P6 or P7; nothing requires an
  intelligence service to run (B.5 #1).

## Operating

- **SSRF (P14).** HTTP page fetching connects only to validated public
  addresses (pinned at connect time; every redirect hop re-checked); a refused
  destination ends `unsafe_destination` (final, not retried). Tor/proxy fetches
  check literals and internal names on every hop; the browser checks every
  request, sub-resource and WebSocket (check at request time, not a pin).
  `workers.fetch.ssrf_allowed_networks` is for fixtures and is refused when
  `environment=prod`. Details and residual risks:
  [P14 security](../phases/p14-production-hardening/security.md) §1.
- **Rate limits (P14, X-14).** A 429 (or 503 with `Retry-After`) widens that
  domain's politeness interval (exponential from `workers.rate_limit_backoff.base_s`,
  `Retry-After` honoured, capped at `max_s`) and is cleared on the next success or
  when the window expires; metric `fetch_rate_limited_total`. Only the
  interval changes: the task still retries under its normal budget.
- **Declared size (P14, X-15).** A non-media response whose `Content-Length`
  exceeds the body limit ends `too_large` without being streamed.
- Metrics (bounded labels: pool, outcome, op): `fetch_attempts_total`,
  `fetch_frontier_ops_total`, `fetch_escalations_total`,
  `fetch_bytes_total`, `fetch_media_probe_bytes_total`,
  `fetch_redirects_total`, `fetch_duration_seconds`,
  `fetch_lost_claims_total`, `fetch_record_errors_total`,
  `worker_active_attempts`, `worker_state`.
- Worker states: `ready`, `degraded` (network suspect / browser
  relaunching), `unavailable` (fetcher cannot start — no claims),
  `offline` (confirmed local outage — no claims), `overloaded` (process
  RSS above `limits.max_memory_mb` — no claims), `draining`.
- Network health probes (`workers.network_health.probe_endpoints`) must be
  ≥ 2 independent endpoints; disable only on air-gapped hosts.
- Browser pools need Chromium on the host (`playwright install chromium`);
  the app container image carries no browser.


## Strict navigation policy

Optional policy restricting every network navigation (HTTP, Tor, browser) to the configured piracy-site domains, plus
bounded external redirect chains for candidate download links. Off by default. Semantics, configuration pointer and
limitations: [strict-navigation.md](strict-navigation.md). HTTP/Tor: enforced in `HttpFetcher._run` before every request
(`TorFetcher` inherits it).

Navigation persistence (attempt row, then navigation row) is **not atomic** and has no outbox: a storage failure between
them propagates (the task is deferred and re-fetched as a new attempt), leaving an attempt without its navigation row.
Accepted for Phase 4; see [strict-navigation.md](strict-navigation.md). Browser SSRF is a URL/DNS-time check, not a network
pin — DNS rebinding is not prevented. External `nofollow` mirror links become non-followed `review_candidate` leads (they
never reach a fetch worker). Cross-machine TLS persistence has **not** been tested by the Crawler-side session.

### Browser strict navigation enforcement

(`crawlers/browser.py`; only when the pool is built with a policy — otherwise the pooled, unchanged path is used.)

* `BrowserPool.page(setup=…)` creates a **dedicated context per fetch**: `_PageObserver.install` registers the
  context-level `route` and `route_web_socket` and the `response` listener **before** the page exists, so popups and new
  tabs are covered from their first request; `service_workers="block"`, `accept_downloads=False`; the context is retired
  (closed) with the page.
* `_PageObserver.route`: SSRF (`destination_ok`) → policy (`_policy_allows`) → resource-type/filter interception →
  `_forward_strict`. Main-frame navigations (page, JS `location`, meta refresh, popups, new tabs) go through
  `NavigationTracker.check` (charged); sub-resources, sub-frames and websockets through `screen` (read-only: in-scope hosts
  and, in a candidate traversal, the destination's own host). A popup's first request has no frame yet and is treated as
  a new page's main-frame navigation; ad/tracker/shortener-looking popups are refused even inside a traversal.
* **Chromium redirect limitation**: after `route.continue_()` (and after `route.fulfill()` of a 3xx) Chromium follows
  redirects without calling the route again (verified with a standalone local-server probe), so a route check sees only
  the first URL of a chain. Strict mode therefore fetches with `route.fetch(max_redirects=0)`: a sub-resource chain is
  followed hop by hop with every hop screened (≤ 10); a main-frame redirect is aborted and re-issued as a fresh
  policy-checked `page.goto(target)` (`_redirect_main` / `_follow`, charged once; loops detected; bounded by the
  navigation deadline); a popup's redirect is policed but not followed.
* **Phase 4:** the non-strict (pooled) path no longer uses `route.continue_()`. `_PageObserver.route` always ends in
  `_forward` (`route.fetch(max_redirects=0)`, per-hop SSRF check, main-frame redirects re-issued via `_redirect_main` /
  `_follow`; tracker checks only when a policy exists). Pooled contexts also get `service_workers="block"` and a
  context-level `BrowserPool.context_guard` so popups/new tabs are SSRF-checked. A main-frame loop or > 10 hops maps to
  `REDIRECT_ERROR`; a `route.fetch` timeout maps to `TIMEOUT`. Details, tests and remaining limits:
  [strict-navigation.md](strict-navigation.md#redirect-ssrf-handling-in-the-browser-phase-4).

## Routing script-built download controls to the browser pool (2026-12-08)

`needs_js` used to mean "anchor-poor page". A content page with dozens of anchors whose *download* controls are built by script
(`<a href="#" data-x=...>` set on load, `<button type="button" data-open=...>` that calls `window.open`) was never sent to the browser pool,
so those mirrors were invisible. Setting `workers.fetch.script_controls_need_js` (env `CRAWLER2_WORKERS__FETCH__SCRIPT_CONTROLS_NEED_JS`,
default false) makes `signals.script_download_controls` count such controls (download/mirror text, a script hook, and no followable link:
no `href`, a `#`/`javascript:` href, or a `type=button` button; form submit buttons and plain in-page jumps are not counted). A page with
at least one is `needs_js` (signal `script_download_controls=N`) and is re-queued to the browser queue; the HTTP result is still recorded.
Enable it only where a browser worker runs, or the re-queued pages wait for one. In the browser the rendered DOM exposes `js_generated`
hrefs and click discovery (`auto`) exposes `window.open` targets. Measured against FilmHub ground truth: 65 of 65 movie pages with JS
mirrors flagged, 0 of 35 others.

## Cookies and Referer across attempts (2026-12-08)

By design no cookie survived an attempt and no `Referer` was sent, so every request looked like a new visitor. Sites that count
attempts per session (FilmHub `temporary_failure`: 503 for the first two attempts of a session) therefore answered 503 forever, and
sites that check a session cookie or a same-site `Referer` (FilmHub `session_dependent` / `referer_dependent`) refused the follow-up
request. Two opt-in settings change that, both off by default:

* `workers.fetch.cookie_persist_s` (env `CRAWLER2_WORKERS__FETCH__COOKIE_PERSIST_S`, 0-3600): the plain HTTP fetcher keeps cookies for
  that many seconds, bound to the host that set them (`httpx.Cookies` domain matching), in one in-memory jar per fetch process (not
  shared between workers); the jar is dropped as a whole when it ages out or holds more than 2000 cookies. **Never for the Tor
  fetcher**: cookies there would link requests across circuits.
* `workers.fetch.send_referer` (env `CRAWLER2_WORKERS__FETCH__SEND_REFERER`): sends `Referer` when the task carries its originating page
  (strict-mode candidates): full URL to the same origin, origin only to another origin, nothing on an https to http downgrade, no
  credentials or fragment.

Measured live against FilmHub (`mirror-two.test/download/movie-003`, `temporary_failure`): four attempts give 503, 503, 503, 503 with
persistence off and 503, 503, 206, 206 with `cookie_persist_s=60`. In `external_strict` mode the follow-up `/dl/<token>` links on a
mirror page are still not followed (links on external pages never enter the frontier), so the session and Referer dependent
two-step flows need a non-strict crawl of that mirror.


## Live result on the FilmHub test site (2026-12-09)

Fresh data set, `external_strict` on `filmhub.test`, HTTP worker with `script_controls_need_js`, `follow_review_leads` (worker, admit and browser worker), `cookie_persist_s=600`, `send_referer`, one browser worker. Mirror links reached (site ground truth, requests since the run started): `html_anchor` 138/138, `js_generated` 62/62, `onclick_window_open` 26/26, `form_post` 30/30, `shortlink` 0/44 (shorteners stay blocked on purpose) = 256/300; the first run without these settings reached 30/300. Media: hashing a 1.3-2.2 GB video took 4-8 minutes over Wi-Fi (about 5 MB/s). The fingerprinter must be allowed to download from a private test site (testing-only `ssrf_allow_cidrs`, see the Control Center docs), otherwise every encode fails with `source_forbidden`.
