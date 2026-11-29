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


## Strict navigation policy (HTTP/Tor path; Phase 2)

Off by default. Enabled per worker process (static; restart to change):

```
CRAWLER2_WORKERS__FETCH__STRICT__MODE=internal_strict|external_strict
CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=isaidub.com,isaidub.net
CRAWLER2_WORKERS__FETCH__STRICT__MAX_EXTERNAL_REDIRECT_HOPS=3      # external_strict only
```

Code: `crawler2/crawlers/policy.py` (`NavigationPolicy`, `Provenance`, `NavigationRecord`);
enforced in `HttpFetcher._run` **before every request** (initial URL and each redirect
target), in addition to — never instead of — the SSRF guard. A blocked destination is never
sent. `TorFetcher` inherits `fetch`/`_run` unchanged and `build_fetcher` passes it the same
policy, so the Tor path is policed by the same code (hostname checks are local; DNS stays at
the proxy).

- **Domain matching**: lower-cased, IDNA/punycode hostname, trailing dot removed, port and
  userinfo ignored. An allowed domain covers itself and its subdomains on a label boundary;
  `isaidub.com.evil.example`, `evilisaidub.com`, `isaidub.com@evil.example` are external.
  IP-literal entries match exactly. Non-http(s) schemes and unparsable hosts are blocked.
- **internal_strict**: only allowed domains; any external destination → `policy_blocked`.
  No hop ceiling on internal redirects (the global `max_redirects` is not applied under a
  policy); redirect loops (`redirect_error`, `stop_reason=redirect_loop`) and the total
  timeout still apply.
- **external_strict**: internal navigation is free. Only a request whose provenance is
  `LinkClass.CANDIDATE_DOWNLOAD` may leave the allowed domains; every redirect hop (or a
  direct link) whose destination is external consumes 1 of that link's
  `max_external_redirect_hops` (default 3). Internal hops, also inside an external chain, are
  free. Ordinary links never go external. When the budget is spent the next external hop is
  not sent: outcome `redirect_budget_exhausted`.
- **Provenance** (`FetchRequest.provenance`, `None` = seed/ordinary): `link_id` owns the
  budget (not the URL, worker or job); `origin_page_url`, `link_url`, `origin_domain`,
  `chain_id`, `link_class`, `external_hops_consumed`, `charged_url`. Immutable; the fetcher
  evolves a copy and returns it in `FetchResult.navigation.provenance`.
- **Audit** (`FetchResult.navigation`): per-step disposition (`fetched`/`blocked`/`failed`),
  status, hops consumed, `last_fetched_url`, blocked source/destination/domains/verdict,
  `stop_reason`, `pending_url`. `final_url` is the last *fetched* URL, never the blocked one.
- **Retries**: re-submit with `url=navigation.pending_url` (or the origin link) and
  `provenance=navigation.provenance`; the consumed hops carry over and a resumed `charged_url`
  is not charged twice.
- **Local testing (FilmHub)**: unchanged mechanism — `WORKERS__FETCH__SSRF_ALLOWED_NETWORKS`
  (CIDR, dev/test only, refused in prod). Policy and SSRF must both approve.

Not enforced yet: browser/Playwright (navigation, JS redirects, popups), Selenium (no
fetcher exists), frontier tasks (provenance is not serialised into Redis, so a retry through
the frontier cannot yet carry it), candidate-download classification at link extraction, and
persistence of `NavigationRecord` (Scylla). Control Center has no strict-mode fields.
