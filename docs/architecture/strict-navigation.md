# Strict navigation (Internal / External Strict Mode)

> The measurement scripts and result files named below were removed from the repository with the benchmark folders; the figures are kept as recorded.

Current-state description (authoritative for strict navigation). Status: **off by default**; implemented on
the HTTP, Tor and browser fetch paths, link admission and the Redis task lifecycle. Persistence of
`NavigationRecord` is **not** connected; read [Known limitations](#known-limitations-and-open-dependencies).

## Flow

```
page fetched ─► extraction ─► urls.discovered ─► LinkAdmissionService (discovery)
   (HttpFetcher/BrowserFetcher)   (page, links,         │ classify_link()  [extraction/linkclass.py]
                                   anchor text)         │ policy.is_internal(host)
                                                        ▼
                         in scope ─► ordinary task          candidate download (external_strict) ─► task + TaskContext(link_id, Provenance)
                         else      ─► NOT admitted (logged)                                          │
                                                                                                    ▼
                                    Redis frontier  (task id = url_id~hash(link_id); ctx stored in the task hash)
                                                                                                    │ claim (Claim.context)
                                                                                                    ▼
                         WorkerRuntime ─► FetchRequest(url = resume_url or claim.url, provenance)
                                                                                                    ▼
                         HttpFetcher / TorFetcher / BrowserFetcher
                              NavigationTracker.check()  ◄── NavigationPolicy.decide()   (+ SSRF guard, independently)
                                                                                                    ▼
                         FetchResult.navigation (NavigationRecord) ─► decide() ─► complete | fail(context=resume) | defer(context=resume)
```

Ownership: **extraction/linkclass** says *why* a URL would be visited; **discovery admission** decides
*whether it enters the frontier* and attaches provenance; **frontier** stores/returns the context
opaquely; **worker runtime** rebuilds provenance and writes back progress; **NavigationPolicy** decides
*whether a request may be sent*; **SSRF guard** (`core/netguard.py`) separately decides *whether the
destination is a safe address*. Both must approve every request.

## Presets (`crawler2/crawlers/policy.py`)

| | `internal_strict` | `external_strict` |
|---|---|---|
| allowed-domain pages and redirects | allowed, no hop ceiling | allowed, free |
| external destination | blocked before sending (`policy_blocked`) | only for a `candidate_download` link, 1 hop each, ceiling per link (default 3) |
| ordinary / ad / tracker external | blocked | blocked |
| links found on an external page | never admitted | never admitted |

* **Domain matching**: lower-cased IDNA hostname, trailing dot removed, port/userinfo ignored; an
  allowed domain covers itself and its subdomains on a label boundary (`isaidub.com.evil.example` and
  `evilisaidub.com` are external). IP-literal entries match exactly. Unparsable hosts and non-http(s)
  schemes are blocked (`block_invalid`).
* **Hop accounting (external_strict)**: every redirect whose destination is external costs 1 of the
  originating link's budget (external→external too); a direct external candidate link is hop 1;
  internal hops cost nothing, also inside an external chain. When the budget is spent the next external
  request is **not sent**: `redirect_budget_exhausted`. The budget key is `link_id`, never URL, worker,
  job or queue.
* **Loops**: a repeated URL ends the chain (`redirect_error`, `stop_reason=redirect_loop`). * **Redirect-hop ceiling (all paths, strict or not)**: the initial request is hop 0 and is not a
  redirect; every redirect transition is one hop, same-origin or cross-origin. `workers.fetch.max_redirects`
  and `browser.max_redirects` (default **3**) transitions are followed; the next one is not requested
  (`redirect_error`, strict `stop_reason=redirect_limit_exceeded`, traversal status `redirect_limit`; the
  refused `Location` stays in the recorded redirects as evidence). A policy refusal (external not permitted,
  external budget) keeps its own reason and takes precedence; the ceiling never charges an external hop. The
  external budget above is a separate, per-link control. The media hasher uses the same rule
  (`crawler2/core/redirects.py`).

## Link classification (`crawler2/extraction/linkclass.py`)

`classify_link(target, source_url=, relation=, anchor_text=, nofollow=, internal=)` →
`LinkClassification(kind, confidence, reasons)`; kinds: `internal_navigation`, `candidate_download`,
`media`, `advertisement`, `tracker`, `shortener`, `external_navigation`, `unknown`.

Evidence used (all carried by the existing `urls.discovered` contract): target URL, relation, anchor
text, `nofollow`, whether source/target are in the allowed domains. Rules, in order: (1) ad / tracker /
shortener host-label or path patterns and a short list of public shorteners always win; (2) media by
extension/manifest; (3) a **candidate download** needs a real anchor on an *allowed-domain* page and
score ≥ 0.5: download-intent anchor text (+0.5), a `download|dl|mirror|getfile` path segment (+0.4),
download query parameter (+0.1); an external `nofollow` link never becomes a candidate — with download evidence it
becomes a **`review_candidate`** instead (see below); (4) otherwise
`internal_navigation` / `external_navigation`; non-anchor external relations are `unknown`. An external
URL is never a download for being external or containing "download"/"file"/"stream". No site-specific
host lists. Richer evidence (element attributes, surrounding text, existing domain intelligence) would
need a `urls.discovered` contract bump and is not used.

## Provenance and `link_id`

`Provenance` (frozen; `crawlers/policy.py`): `link_id`, `origin_page_url`, `link_url`, `link_class`
(`ordinary`|`candidate_download`), `origin_domain`, `chain_id`, `external_hops_consumed`, `charged_url`,
`resume_url`, `link_kind`, `classification_confidence`, `strict_mode`, `max_external_hops`.
`link_id = "lnk_" + sha256(page_url \n link_url)[:24]` — derived, so re-extraction, retries and recovery
never mint a new identity or a fresh budget. `strict_mode`/`max_external_hops` record what admission
used; the **worker's configured policy is authoritative**. JSON form: `to_json()/from_json()` (`v:1`).

## Redis task lifecycle

A candidate download is admitted with `TaskContext(key=link_id, payload=Provenance.to_json())`; the frontier
stores it opaquely, returns it on `claim`, and the worker writes the evolved provenance back on `fail`/`defer`
so a retry resumes at the failed hop without resetting or double-charging the budget. Mechanics (task ids,
Lua arguments, crash semantics): [frontier.md](frontier.md#per-task-context-strict-navigation).
External destinations are never admitted as tasks; ordinary tasks carry no context.

## Browser enforcement

Same `NavigationPolicy`/`NavigationTracker` as HTTP, enforced before any request leaves Chromium: a dedicated
context per strict fetch with hooks installed before any page exists (so popups/new tabs are covered from their
first request), service workers blocked, every request gated by SSRF + policy, redirects followed by the crawler
rather than by Chromium. Implementation details and the Chromium redirect limitation:
[fetch-workers.md](fetch-workers.md#browser-strict-navigation-enforcement). The redirect handling below applies to
**both** strict and non-strict browser fetches. A refused or exhausted main
navigation is `policy_blocked` / `redirect_budget_exhausted`; a script navigation blocked *after* the page loaded
leaves the page result `ok` with the block recorded in the `NavigationRecord`.

## Redirect SSRF handling in the browser (Phase 4)

Chromium follows redirects after `route.continue_()` — and after a fulfilled 3xx — without calling the route again
(re-verified in Phase 4 with a local two-server probe: the "forbidden" server received the redirected request). The
pre-Phase-4 non-strict path (`route.continue_()`) therefore SSRF-checked **only the first URL of a chain**. Measured
before the fix, with an allowed first URL on `127.0.0.1` and a disallowed `127.0.0.2` target, the disallowed server
received a request for: main-frame redirect, multi-hop redirect, popup, `fetch()` redirect, sub-resource (`<img>`)
redirect and download redirect. A *JavaScript* navigation (`location.href = …`) was already caught, because it is a new
request and so a new route event.

| Redirect type | Strict | Non-strict (before) | Non-strict (now) |
|---|---|---|---|
| main-frame HTTP redirect, every hop | checked, charged | first URL only | checked: aborted and re-issued as a fresh `goto` (`_redirect_main`) |
| sub-resource / `fetch()` / download redirect | checked per hop | first URL only | checked per hop in `_forward` (≤ 10 hops) |
| JS / meta-refresh navigation | checked (new request) | checked | checked |
| popup / new tab | checked (context-level route) | **unprotected** (`page.route` is not inherited) | pooled contexts carry a context-level guard (`BrowserPool.context_guard`) that applies SSRF + redirect handling to pages without a page route |
| redirect loop / hop budget | `redirect_loop` / budget | Chromium's own cap | refused by the crawler (`REDIRECT_ERROR`, > 10 main-frame hops) |

Every pooled and dedicated context now routes through one forwarder (`_PageObserver._forward`): `route.fetch(max_redirects=0)`,
inspect `Location`, SSRF-check (and, under a policy, screen/charge) the target, and only then request it. A rejected hop
is aborted (`blockedbyclient`) and never requested; a main-frame rejection ends the fetch as `UNSAFE_DESTINATION`
(or the policy outcome in strict mode) instead of returning an empty page. Method semantics follow RFC 9110: 303, and
301/302 after a POST, become a body-less GET; 307/308 keep method and body. A main-frame 307/308 of a **non-GET**
navigation is followed in place (so the method survives) and the page URL stays the first URL. Request headers, cookies
and referer are those `route.fetch` takes from the browser request/context. Pooled contexts now block service workers
(they bypass page routes).

Proof: `tests/contract/crawlers/test_browser_redirect_ssrf.py` (real Chromium, two local servers; the forbidden server's
request log must be empty for main-frame, multi-hop, JS, popup, `fetch()`, sub-resource and download redirects; plus
allowed chains, loop, hop budget and POST/303/307 semantics).

**Remaining limitations (do not read this as complete SSRF protection).** The browser check is still a URL/DNS check,
not a network-level pin: Chromium resolves the name again when `route.fetch`/the browser connects (TOCTOU / DNS
rebinding). Non-strict fetches now buffer every response through Playwright's network stack (like strict mode): about
+4 ms and +8 MB per fetch on the bench in [usage.md](../../usage.md), but large downloads are buffered in memory. A
popup's own redirect chain is policed on its first request only and not followed. Sub-resource responses are
fulfilled by the crawler, so page-visible redirect metadata (`response.redirected`) differs from native behaviour.

## Configuration

Variables, examples and restart rules live in one place: [usage.md](../../usage.md#strict-navigation-optional).
Settings are static (read at process start); the worker's configured policy is authoritative, the admission
process only stamps `strict_mode`/ceiling into provenance for audit.

## `NavigationRecord` (`FetchResult.navigation`, `to_dict()` v1)

Crawler-side contract (`crawlers/policy.py`). Current fields:

| Group | Fields |
|---|---|
| identity | `provenance.link_id` (stable), `provenance.chain_id` (= `link_id` for admission-created candidates, `""` otherwise), `provenance.origin_domain`, `origin_page_url`, `link_url`, `link_class`, `link_kind`, `classification_confidence` |
| policy | `mode`, `max_external_hops`, `provenance.external_hops_consumed`, `provenance.strict_mode`, `provenance.max_external_hops` (admission-time copy) |
| outcome | `status` ∈ `success`, `budget_exhausted`, `policy_blocked`, `fetch_failed`, `timeout`, `redirect_loop`, `ssrf_blocked`; `stop_reason` (None = chain ended normally; else e.g. `external_hop_budget_exhausted`, `external_not_permitted`, `external_not_candidate_download`, `popup_not_candidate_download`, `external_subrequest_not_permitted`, `invalid_or_unsupported_url`, `redirect_loop`, `ssrf_blocked`, `transport_failure`) |
| evidence | `last_fetched_url`, `blocked_source_url`/`blocked_url`/`blocked_source_domain`/`blocked_domain`/`blocked_verdict` (the **first** block), `pending_url` (approved, never answered), `steps[]` ≤ 300 `{url, disposition fetched\|blocked\|failed, verdict, reason, status, external, hops_consumed, at}` |
| time / surface | `started_at`, `finished_at` (UTC ISO-8601, ms), `surface` `http`\|`browser` |
| resume (provenance) | `charged_url`, `resume_url` — carried in the Redis task context and, since the persistence integration, also in `to_dict()` |

Semantics: one record per fetch **attempt** (a retried traversal yields one record per attempt, same `link_id`);
a blocked destination has no `status` and is never marked fetched; `status=success` means the chain ended without
a policy/transport stop (an HTTP error page at the end is `fetch_failed`). `to_dict()` is JSON-safe and is the
serialisation boundary; `Provenance.to_json()` is the (separate, smaller) task-context form.

### Persistence status

Store: `ScyllaStorage.navigation` (`ScyllaNavigationRepository`, schema V008–V010; schema in `crawler2/storage/scylla/cql/V008`-`V010`).

| Step | State |
|---|---|
| `StorageRecorder.record` → `navigation.record(result.navigation, recorded_at=<record.finished_at, tz kept>, fetch_attempt_id=attempt.fetch_attempt_id)` after the attempt is stored; only when `result.navigation` is not None; `build_recorder` passes `storage.navigation` | **Implemented** |
| Call semantics (attempt id, own completion time, timezone, no call without navigation / for non-attempts, error handling, `to_dict()` includes `resume_url`/`charged_url`) | **Unit-tested** (`tests/unit/crawlers/test_recorder_navigation.py`, fake store) |
| Real Scylla (test keyspace, Docker network of one host): exact `status` and all Phase 3 fields read back, same-attempt replay converges, distinct attempts at the same millisecond both survive | **Integration-tested** (`tests/integration/crawlers/test_navigation_persistence.py`, `tests/integration/storage/test_navigation.py`) |
| Field-by-field real-repository readback (all Phase 3 fields incl. `classification_confidence`, `resume_url`, `charged_url`, step fields, tz-aware timestamps, sparse/`None` record, all 7 statuses) | **Integration-tested** (Phase 4, same file) |
| Failure semantics with a stand-in repository: outage → `StorageUnavailableError` propagates; `InvalidRecordError` logged and dropped (one call, no retry); a generic `StorageError` is **not** mistaken for an invalid record | **Integration-tested** (Phase 4) |
| Across machines over TLS + authentication | **Not verified** (see Known limitations) |

Failure semantics: a `StorageError` from the navigation store **propagates** — the runtime defers the task (target not
charged) and the re-fetch is a new attempt with its own id and `finished_at`. Consequently the earlier attempt row can
exist **without** its navigation row (there is no outbox/retry of the original record). An `InvalidRecordError` (empty
identity such as `origin_domain`; can never succeed) is logged as `navigation_record_invalid` and dropped so the task is
not re-fetched forever; the attempt stays recorded. The crawler always supplies `fetch_attempt_id`, so identity is the
attempt id, never a regenerated value. Link-admission blocks (links never queued) are only logged and counted. Guarantee, precisely: *a navigation record is
written at least once per attempt that completed and was recorded, unless the process dies or the store is down between
the attempt row and the navigation row* — that window is the failure window; there is **no outbox and writes are not atomic**
(accepted for Phase 4; a transactional outbox is future work before the system is used for critical evidence or audit
guarantees). Recovery path: the deferred task re-fetches as a new attempt with a new id and writes its own navigation row;
the orphaned attempt row is never rewritten or reused, so attempt identity is not corrupted, but nothing reconciles it Within one
`record()` call the attempt id and the original `finished_at` are fixed; a deferred task's re-fetch is a **new**
attempt (new id). Known read gap (Scylla-side): `NavigationRow` does not expose `blocked_source_url`/`blocked_source_domain`
although the record carries them.

## Known limitations and open dependencies

Phase 3 is **not** production-ready. Nothing below is hidden elsewhere.

1. **Persistence is wired and integration-tested on one host, but not verified across machines** (TLS + auth) —
   see [Persistence status](#persistence-status); a storage failure can leave an attempt without its navigation record.
2. **Browser SSRF is a check, not a network pin.** The non-strict redirect gap is **fixed** (Phase 4, see
   [Redirect SSRF handling](#redirect-ssrf-handling-in-the-browser-phase-4)); a hostname that resolves differently when
   Chromium connects (DNS rebinding) is still not prevented, and a main-frame 307/308 of a non-GET navigation is
   followed in place.
3. **Shortener-wrapped downloads** (e.g. FilmHub `shortlink-*`) are classified `shortener` and cannot start a traversal.
   Conservative by design; whether and how to allow them is an open policy decision. Any proposal must keep original
   page provenance, the stable `link_id`, the per-link hop budget (the shortener hop counts), SSRF, the policy and
   external-destination isolation.
4. **Crash progress**: hops spent inside a crashed attempt are not persisted and are re-walked on retry; a
   runtime-generated timeout writes no progress.
5. **Popups**: a popup's own redirect chain is not followed (its first request is policed and charged in strict
   mode; SSRF-checked in non-strict mode, where popups are also closed immediately).
6. **Static configuration**: restart workers and the admission process after any change.
7. **Browser cost**: strict browser fetches use a fresh context and `route.fetch` for every request — slower and heavier
   than the pooled path; size strict browser pools accordingly. SSRF in the browser is a check, not a pin.
8. **Classification evidence** is limited to the `urls.discovered` contract (URL, relation, anchor text, `nofollow`,
   scope); JS-generated links and countdown pages are not interpreted; a missed candidate is simply not followed.
9. **Control Center** has no strict-mode fields; Selenium is not implemented; Tor browser is not covered.
10. **Unverified**: any two-machine operation (shared Redis, Scylla over the network) and a full FilmHub qualification
    (see [Phase 4 qualification](#phase-4-qualification-dhanush-ubuntu-crawler-side)).
    *Update 2026-12-01: the Crawler→Scylla two-machine path over verified TLS and a bounded FilmHub run are now measured, see
    [Phase 4 closure](#phase-4-closure-2026-12-01-dhanush-ubuntu). A shared-Redis two-machine run is still unverified.*
11. **External `nofollow` mirrors → review candidates (Phase 4 completion; supersedes the earlier "0 candidates" finding)**:
    FilmHub marks its `⬇ Download Mirror N` links `rel="nofollow"`. They are still never *confirmed* candidates, but an
    external `nofollow` anchor on an allowed-domain page with download evidence (anchor download-intent text scoring ≥ 0.5,
    or any download evidence plus a `mirror*`/`dl*`/`download*` host label) is now `LinkKind.REVIEW_CANDIDATE`
    (`review_candidate`), with confidence capped at 0.4 (< 0.5, so `is_candidate` stays false) and reasons beginning
    `external_nofollow`. Ads, trackers, shorteners and media are decided first and still win; internal `nofollow` and
    ordinary (non-nofollow) mirrors are unchanged; an external `nofollow` link with no download evidence stays
    `external_navigation`. A review lead is **never queued, never followed and never charged**: admission records it in
    `LinkAdmissionService.review_log` (link id, source page, URL, anchor, kind, confidence, reasons, mode), the structured
    log `strict_review_lead` and the `strict_review_candidate` metric label. It is *not* in `blocked_log`. Persistence: no
    schema change — `link_kind` is free text, so a navigation record whose provenance carries `link_kind=review_candidate`
    reads back unchanged (integration test). *Update (Phase 5): leads are now durable. `LinkAdmissionService` maps each lead onto
    `ReviewCandidate` and writes it with `storage.review_candidates.record` (V011),
    using the event's `occurred_at` as `observed_at`, the event's `event_id` as `causation_id` and its `correlation_id` (nullable).
    Persistence happens after frontier admission; `InvalidRecordError` drops and logs the lead, `StorageUnavailableError`
    propagates so the event is redelivered (at-least-once, idempotent, no outbox). Only strict mode produces leads.*
    *Update (2026-12-08): opt-in `workers.fetch.strict.follow_review_leads` (env `CRAWLER2_WORKERS__FETCH__STRICT__FOLLOW_REVIEW_LEADS`,
    default false, `external_strict` only). When on, each lead is still recorded as above and is also admitted as a download candidate under
    the same per-link external-hop budget (`strict_review_followed` metric label); ads, trackers and shorteners remain blocked. It exists
    because FilmHub marks every mirror `rel="nofollow"`, so with the default the 2026-12-08 strict run reached 0 of the 138 plain-anchor
    and 44 shortlink mirrors. Leave it off where the never-follow guarantee matters.* **Precision/recall of this category is
    unmeasured: FilmHub ground-truth credentials are unavailable, so only the old-vs-new classification diff was run.**
12. **Former timing-sensitive test fixed**: `test_e2e.py::test_b51_…` killed the first worker after a fixed 1.5 s, but on
    a fast host the fixture drains in ≈1 s, so no lease was held and `recovered` was 0 (4/4 failures, counters showed
    claimed = completed + retried + exhausted, i.e. nothing abandoned). It was a test race, not a frontier defect; the test
    now kills the worker only once `stats().leased ≥ 1` and passes (2/2 repeated runs, plus the full suite). Lease recovery
    itself is also covered by `tests/integration/frontier`.

## Phase 4 qualification (Dhanush-Ubuntu, Crawler-side)

Environment: Dhanush-Ubuntu (Ryzen 7 7435HS, 15 GiB), Playwright 1.62.0, Chromium for Testing 159.0.8154.6 (revision 1255
installed; Playwright 1.62.0 expects revision 1234 — a throw-away `PLAYWRIGHT_BROWSERS_PATH` directory of symlinks under the
session scratch dir mapped 1234→1255; nothing in the repository or the system install was changed). Local Docker stack
(Redis 7.4, Scylla 6.2.3, MinIO) on the same host; **no cross-machine test**.

| Command (summary) | Result |
|---|---|
| `RUN_BROWSER_TESTS=1 pytest tests/contract/crawlers` | 106 passed, 22 skipped (skips: fetcher-contract cases not applicable to the browser/tor/http variant) |
| `… tests/contract/crawlers/test_browser_redirect_ssrf.py` | 12 passed (new) |
| `… tests/integration/crawlers/test_navigation_persistence.py` (RUN_INTEGRATION_TESTS=1, real Scylla test keyspace) | 12 passed (11 new: every field, sparse record, all 7 statuses, outage/invalid semantics, attempt ids) |
| `tests/unit/{discovery,frontier,crawlers,extraction}` | 415 passed |
| `tests/integration/{frontier,crawlers}` (Redis db 9, per-test namespace) | 84 passed, 1 failed (pre-existing timing test, item 12) |
| `pytest -q` (standard, no integration/browser) | 1261 passed, 236 skipped |

FilmHub (synthetic, LAN `filmhub.test` = 192.168.29.136, exemption `192.168.29.136/32`; request ledger ≤ 50, conservatively counting blocked requests as sent):
catalogue + 5 movie pages (`movie-002…006`); 221 links: 185 internal, 28 advertisement, 7 external (all mirror links,
`nofollow`), 1 shortener (`shortlink-two.test`, anchor "⬇ Download Mirror 3"). **0 ads/trackers/shorteners misclassified
as candidates; 0 candidates found (7 false negatives, item 11).** Policy probes (mirror link given explicit candidate
provenance): `internal_strict` → mirror/ad/shortener all `policy_blocked` (`external_not_permitted`, not requested);
`external_strict` → mirror admitted (`allow_external_download`, 1 hop), ad and shortener `external_not_candidate_download`;
`movie-100` mirror → 302 → `ads-three.test` (200), 2 hops, `success`. Browser (external_strict vs unpoliced) on the
mirror page: strict sent 4 requests and blocked 3 external sub-requests (ads-three creative, two trackers) with
`stop_reason=external_subrequest_not_permitted`; non-strict sent 6. The ground-truth API was not queried (no credential in
configuration) — **no ground-truth comparison**, errors/timeouts: 0. This is a bounded synthetic qualification, not
production evidence.

Bounded local benchmark (same input, same host; 25 fetches of redirect→page with css/js/png, first 3 discarded):
non-strict before/after change: median 247.5/247.9 ms → 251.4/251.7 ms (+≈1.5 %, +4 ms; dominated by the 0.2 s settle),
Chromium RSS ≈ 475 → ≈ 482 MB, requests per fetch 4 → 5 (the redirect is now a visible re-issued navigation); strict
255.7 ms, 485 MB. Navigation write (200 rows, real Scylla, Docker network): median 0.5 ms, p95 0.6 ms; `latest()` read
median 0.8 ms, p95 1.2 ms. Redis frontier (300 tasks): admit/claim/complete median 0.2 ms each. Single run on one machine;
indicative only.

## Phase 4 closure (2026-12-01, Dhanush-Ubuntu)

Host: Dhanush-Ubuntu (ASUS TUF A15 FA506NCR, Ryzen 7 7435HS, RTX 3050 Laptop, 15 GiB), 192.168.29.126 on `wlp3s0`.
Repo base `1b56157`. This section supersedes the 2026-11 environment note above: Chromium is now the **native Playwright 1.62.0
build, revision 1234 (Chromium 151.0.7922.34)** in `~/.cache/ms-playwright/chromium-1234` — no symlink mapping. The earlier
"133 passed but Chromium missing" report was a skip artefact: `RUN_BROWSER_TESTS` / `RUN_INTEGRATION_TESTS` unset (or run in
the app container, which has no Chromium) turns the browser and stack tests into skips. With both set (as
`scripts/test-crawlers.sh` does) the tier ran against real Chromium.

| Tier | Command (host, compose stack up) | Result |
|---|---|---|
| Contract + integration crawlers, real Chromium 1234 | `scripts/test-crawlers.sh -q -rs` | 134 passed, 22 skipped (133 before the redirect-timeout test was added; 134 reproduced independently by NitKit) ("not applicable to browser/tor/http" parametrisations), 0 failed |
| Browser contract only | `RUN_BROWSER_TESTS=1 pytest tests/contract/crawlers` | 107 passed + 1 failed on the first run, 71/71 on rerun of `test_fetcher_contract.py` (see below) |
| Redirect SSRF (real Chromium) | `RUN_BROWSER_TESTS=1 pytest tests/contract/crawlers/test_browser_redirect_ssrf.py` | 15 passed (14 existing + 1 new) |
| Redis frontier (compose Redis, db isolated, no flush) | `RUN_INTEGRATION_TESTS=1 pytest tests/integration/frontier tests/unit/frontier` ×3 | 75 passed ×3 (lease-recovery race stable) |
| Review-candidate / nofollow | `pytest tests/unit -k "review or nofollow"` | 16 passed |
| Static | `ruff check .`, `ruff format --check .`, `mypy` | ruff clean, format clean, mypy **51 errors in 9 older files — unchanged from the previous report, none introduced** |

* The one first-run failure, `test_unreachable_targets` (`does-not-exist.invalid` returned `timeout`, expected `dns_error`),
  is environmental: this host resolves through a local stub on `127.0.0.1:5300`, which was slow for that NXDOMAIN under load.
  `getent` answers in 0.34 s and the full file passed on rerun; it was not changed.
* **Redirect SSRF coverage** (every hop is checked before it is sent; a rejected hop gets zero requests): main-frame, multi-hop,
  popup, JS `fetch()`, sub-resource and download redirects, loops, hop budget, POST/303 vs POST/307, Referer, cookie state — all
  were already covered; the only gap was **timeout during a redirect**, now
  `test_timeout_during_a_redirect_never_reaches_a_rejected_destination`. **Limitation unchanged: this is a URL/DNS check, not a
  network pin; DNS rebinding is not prevented.**
* **Review candidates** stay unqueued, unfollowed, uncharged, confidence ≤ 0.4; leads are in logs/memory only (not durable);
  durable storage would be an additive Scylla migration coordinated with NitKit (not done).

### Cross-machine Crawler → Scylla over verified TLS

Client Dhanush-Ubuntu 192.168.29.126 → NitKit isolated node `192.168.29.226:29042` (direct IPv4, no DNS/hosts), role
`crawler2_app`, keyspace `c2_xhost`, CA fingerprint `344ab41a…c344` (matches NitKit's), `server_hostname` = the IP (IP SAN
validated), no `verify=False`. Reproduce: `python -I benchmarks/p4-fetch/xhost_nav_check.py OUT.json` (credentials from the
gitignored `secrets/xhost/creds.env`, never printed). Verified from the client: TLS+auth connect; `CREATE TABLE` and
`DROP KEYSPACE` → Unauthorized; wrong password and no credentials → AuthenticationFailed; plaintext → rejected by the driver.
Persisted with the real `ScyllaNavigationRepository`: all Phase 3 fields read back (including `link_kind=review_candidate`,
confidence 0.4, original-offset timestamps); same-attempt replay idempotent; two attempts at one `recorded_at` both kept; NaN
confidence rejected with nothing written; unreachable port → `StorageUnavailableError`; N1–N4 reads return the rows. Run
`a1c5d825` (2026-12-01T12:42:02Z) was **independently re-read by NitKit** and matched (1/2/1/0/30 rows; millisecond
`recorded_at` precision). My "other keyspace" probes were weak (missing table/keyspace); NitKit's `system.roles` and
`crawler2_it_*` rejections are the authoritative evidence.

### FilmHub bounded qualification (LAN synthetic, 192.168.29.136, ground truth unavailable)

`benchmarks/p4-fetch/filmhub_campaign.py`: 10 pages, 96 browser-observed requests (cap 150). Catalogue + 5 movies (non-strict):
296 links → 258 internal, 25 advertisement, 10 `review_candidate` (all external `nofollow` mirrors, confidence 0.4), 3 shortener;
**0 ads/trackers/shorteners became candidates**, nothing queued. Strict probes with the mirror and shortener given candidate
provenance: `internal_strict` → `policy_blocked/external_not_permitted` after 1 request; `external_strict` → `policy_blocked`
`external_subrequest_not_permitted` (7 and 4 requests). **Not run (page cap): the ad probe pair and a non-strict popup /
redirect-chain probe; those paths are covered by the browser contract tests, not re-measured on FilmHub.** No ground truth, so
precision/recall are **untested**.

### Performance (Dhanush-Ubuntu, single runs, indicative)

Results in `benchmarks/p4-fetch/results/phase4-*-2026-12-01-dhanush-ubuntu.json`.

## Phase 5 FilmHub pre-campaign checks (2026-12-01, Dhanush-Ubuntu, no ground truth)

`benchmarks/p5-filmhub/precheck.py` (result in `benchmarks/p5-filmhub/results/precheck-2026-12-01-dhanush-ubuntu.json`), crawler
`7e16238`, against FilmHub 192.168.29.136 with `Host` headers (no DNS or hosts-file dependency), 109 plain HTTP requests per
run (the script was run twice, so about 218 requests were sent to FilmHub in total, outside any crawl campaign):

| Check | Result |
|---|---|
| `/sitemap.xml` | 200, 103 `<loc>` entries, **100 distinct movie URLs** |
| All 100 movie pages | **100 × 200**, 0 other statuses |
| Range on `stream-one.test/media/movie-001` | `bytes=0-1023` → **206**, `Content-Range: bytes 0-1023/434285011`, `Accept-Ranges: bytes`; out-of-range start → **416** `bytes */434285011`; HEAD → 200 with the same length |
| Mirror entry (movie-001, no redirects followed) | mirror-one → 404; mirror-two → 302 to `ads-three.test` (an ad chain); mirror-three → 302 to its own `/r/…` hop. Behaviour differs per host/session, as designed |
| Shortlink `shortlink-two.test/xj8RZ6r` | 200 (interstitial page) |
| Ground-truth API without credentials | **401** (reachable; auth required) |

**Not verified, and why:** interrupted-stream (`broken`) mirrors, `temporary_failure`/`rate_limited`/`expired` behaviours and
session/referer dependence — which mirror shows which behaviour for a session is only known from the ground-truth API, whose
credentials are unavailable (the credentials in the local `piracy-website/.env` are rejected by the deployed server);
the read-only media mount is a server-side property that was not inspected from this host. So the full "all mirrors,
redirects, interrupted streams" campaign and any precision/recall figure remain **untested**; this is not a ground-truth
comparison.

## Phase 5 strict-mode re-audit (2026-12-01, Dhanush-Ubuntu)

Strict mode was not rebuilt. Each checklist item of the Phase 5 brief was mapped to existing tests, the browser path was
re-run with the new egress proxy on (default), and the gaps found were closed with new tests. Selected run: strict policy, admission,
browser contract, integration flow and link classification files together — **134 passed** (host, real Chromium 1234,
`RUN_BROWSER_TESTS=1 RUN_INTEGRATION_TESTS=1`); browser strict contract file alone 26 passed (it had 16 test cases before this audit: 14 test functions, 16 with parametrisation; +10 new cases). *Correction 2026-12-01: an earlier version of this sentence said "was 14", which counted functions, not cases.*

| Brief item | Evidence (test) |
|---|---|
| Single-domain and multiple-domain allowlisting; subdomain/IDNA/bare-entry rules | `test_domain_matching_is_hostname_bounded`, `test_idna_allowed_domain_matches_punycode_host`, `test_allowed_domain_entries_must_be_bare`, `test_internal_redirects_within_and_between_allowed_domains_have_no_ceiling` |
| Approved cross-domain redirects; approved mirror handling and per-link hop budget | `test_candidate_chain_counts_only_external_hops`, `test_internal_redirect_inside_an_external_chain_is_free`, `test_external_strict_candidate_chain_stops_before_the_fourth_external_request`, `test_two_candidate_links_have_independent_budgets_…` |
| Redirect count limits / loops | `test_exhaustion_blocks_before_sending_and_is_auditable`, `test_configurable_ceiling_including_zero`, `test_redirect_loops_are_detected_internal_and_external` |
| Unapproved redirects rejected before sending (every status 301/302/303/307/308, relative/protocol-relative, unsupported scheme) | `test_internal_blocks_external_redirect_before_sending`, `test_all_redirect_statuses_are_policed`, `test_relative_and_protocol_relative_locations_…`, `test_unsupported_scheme_redirect_is_blocked_unsent`, browser `test_internal_strict_blocks_external_http_redirect_before_sending` |
| No external page enqueued; links on an external page never expand the frontier | `test_links_found_on_an_external_page_cannot_be_followed`, admission `test_links_on_an_external_destination_page_never_expand_the_frontier`, `test_advertisements_trackers_shorteners_never_enter_the_frontier`, `test_review_leads_are_recorded_but_never_enter_the_frontier`, flow `test_internal_strict_blocks_external_redirect_and_never_queues_externals` |
| A download redirect to an approved mirror does not crawl other pages of that mirror | browser `test_external_destination_page_cannot_expand_beyond_its_own_host`, `test_candidate_download_popup_is_allowed_and_charged_in_external_strict` |
| Retry paths keep the budget | `test_retry_resumes_the_same_budget_instead_of_resetting_it`, flow `test_external_strict_budget_is_per_link_survives_retry_…` |
| Engines: HTTP and Tor share the policed fetch path; browser enforced per request, popups and new tabs, service workers blocked | `test_tor_fetcher_shares_the_policed_fetch_path`, browser `test_ad_popup_…`, `test_new_tab_navigation_is_blocked`, `test_service_workers_are_blocked_in_strict_contexts`. **Selenium is not implemented** (documented limitation) |
| SSRF still applies inside policy-allowed chains; FilmHub only via the explicit exempt `/32` | `test_ssrf_*`, `test_filmhub_works_only_through_the_explicit_local_test_cidr` |

**Gaps found and closed (new real-Chromium tests, internal strict).** Beyond the existing `location.href`, meta refresh and
iframe cases, an external destination reached through each of these never receives a request: `location.replace`,
`location.assign`, a delayed (timer) navigation, an auto-submitted form POST, a `target=_blank` form, a programmatic
same-tab anchor click, `<link rel=preload/prefetch>`, CSS `@import`, `<object>`/`<embed>`, and a hostile `<base href>`
that redirects relative URLs (13 pages referencing 15 external URLs; **0 requests reached the external host**). Negative control: the same
pages without a strict policy **do** reach the external host (13 of 13 pages, one probed URL per page, 1 request each).

**Not covered / honest limits.** The HTTP-engine tests use an in-process fake transport (decisions are proven by "request
never sent", not over real sockets); the browser tests use a local fixture server, with FilmHub only for the Phase 4 probes;
Tor is covered at the shared-code level only (no Tor network in this environment); extraction still records every link as a
fact (`urls.discovered`) and strict mode refuses at admission/fetch, so "no external link extraction" holds as "no
admission", not "not extracted"; WebSocket `ws://` is refused by the app-side scheme check, not by strict policy. The
browser path now also goes through the egress proxy (see security.md §1.1); strict tests pass with it on.

## Phase 5 FilmHub campaign with ground truth (2026-12-01, Dhanush-Ubuntu)

Ground truth is FilmHub's admin API (deterministic mode, seed 12345, config hash `d8d661d5c4d0`, 100 movies); credentials come from the
gitignored `secrets/filmhub/admin.env`. Scripts: `benchmarks/p5-filmhub/campaign.py` (comparison), `pipeline_persist.sh` +
`persisted_counts.py` (real pipeline recording to NitKit's isolated Scylla node over verified TLS). Results:
`benchmarks/p5-filmhub/results/campaign-…` and `persisted-…` (2026-12-01). Crawler `4fba968`; the egress proxy was on for the browser phase.

**Request budget.** The comparison phases sent **386 requests** to FilmHub in 111 s (FilmHub's own ledger, all user agents: 195 from the
HTTP fetcher, 191 from Chromium) against a cap of 1500; the browser pool *reported* 253 requests for the same pages (it counts requests the
server never saw, such as aborted ones). The persisted pipeline runs added 10 + 40 worker claims (plus the links they discovered).

| Phase | What was compared | Result |
|---|---|---|
| Discovery, HTTP fetcher + extractor, **all 100 movie pages** | page status; mirror links by style; classification of every external link | status **100/100** as expected; mirror link discovery **182 of 300 (60.7 %)**: `html_anchor` 138/138, `shortlink` 44/44, `js_generated` **0/62**, `onclick_window_open` **0/26**, `form_post` **0/30** |
| Classification of the external links found | truth category → predicted kind | ads → `advertisement` **509/509**; mirrors → `review_candidate` **138/138** (never a confirmed candidate: they are `nofollow`); shortlinks → `shortener` **44/44**; **0** ads/shorteners predicted as candidate or review lead (false positives 0 of 691 external links; tracker hosts appear only as scripts/pixels in this site, so trackers were not tested as anchors) |
| Browser pool, **20 pages**, JavaScript run | same comparison | mirror discovery **48 of 60 (80 %)**: `js_generated` **12/12** (static: 0), `html_anchor` 25/25, `shortlink` 11/11, `onclick_window_open` **0/6**, `form_post` **0/6**; again 0 false positives |
| Mirror traversal, HTTP fetcher, `external_strict`, **60 traversals** (20 movies × 3 mirrors) as candidate downloads | entry and final status vs the truth's expected behaviour | entry status matched **59/60**; final status matched **36/60** (24 mismatches, each explained below) |

**The 24 mismatches (23 final-status plus the `broken` entry), with their cause (observed outcome fields, not an independent oracle):** `instant` 14: the crawler probes
media with a Range request and reports **206 / outcome `media`** where the truth says 200 (expected; it never downloads media bodies);
`redirect_chain` 4 and `advertisement_redirect` 1: **`external_hop_budget_exhausted` at the ceiling of 3 external hops**, so the traversal
stops before the file (designed; chains longer than the ceiling are not followed); `temporary_failure` 2 and `rate_limited` 1: one single
attempt sees 503 / 429, while the truth's final status is after retries (a worker would retry through the frontier; a one-shot probe does not);
`expired` 1: the entry returns the page (200); the 410 is behind a link on that page that one traversal does not follow; `broken` 1: the
server promises a very large body and the crawler returns **`too_large`** (it refuses it) instead of reading a truncated stream. (14 + 4 + 1 + 2 + 1 + 1 + 1 = 24.)
No `policy_blocked` outcome occurred (the candidate provenance put every mirror inside its budget).

**Findings.**
1. **Real discovery gap: mirror links shown as `onclick_window_open` buttons and `form_post` forms are never discovered**, even after JavaScript ran
   (0/6 and 0/6 in the browser sample; 56 of the 300 mirror links, 18.7 %, over the whole site). `js_generated` links are found only by the
   browser pool (static 0/62). So a crawler without the browser pool sees 60.7 % of the mirror links; with it, about 80 % on the sample.
   This is a missing feature of extraction, not a policy error; nothing was changed.
   **Addressed 2026-12-02** (Dhanush-Ubuntu, bounded re-run, 313 requests, 0 false positives): `<form>` actions are now recorded
   as `form_action` links with their method (never submitted): HTTP `form_post` **30/30**, browser sample **6/6**. `onclick` literals are
   parsed statically (`onclick` relation); with `browser.click_discovery` (modes `off`/`auto`/`on`; the default has been `auto` since 2026-12-02, commit `202bea3` — it was opt-in when this passage was written) the browser pool fires non-link controls with
   `window.open` stubbed (submits cancelled, every navigation aborted while clicking): browser-sample `onclick_window_open` **6/6**
   (HTTP-only stays 0/26: those URLs exist only after a click). Result: `benchmarks/p5-filmhub/results/campaign-2026-12-02-click-discovery.json`.
   Limitation: the `method` is not yet persisted (no column in `links_by_page_version`); the relation is.
2. No false positives for ads, trackers-as-links or shorteners; ad hosts were correctly refused as leads.
3. The 3-hop external ceiling is the main reason `redirect_chain` mirrors do not reach their file under `external_strict` (4 of 6 chains
   here); raising it is a policy decision for the owner, not changed.
4. Errors during the comparison phases: **0** crawler exceptions; FilmHub answered 404 twice and 503/429 where the truth says it should.

**Persisted pipeline runs** (real `crawler2-worker`, relay, extractor and admission, strict `external_strict`, allowed domain `filmhub.test`,
isolated Scylla node `c2_xhost` over verified TLS as the least-privilege `crawler2_app`, dev Redis throwaway, dev MinIO): run
`p5-persist-20261201T171852Z`: 10 seeds, **40 claims, 37 ok, 3 `http_error`** (FilmHub's deliberate 404/500/403 pages), 1 retry scheduled,
0 lost, 0 report failures, 0 tracebacks in any process, all event streams drained (pending 0, lag 0). Rows in `c2_xhost` afterwards (cumulative
for that keyspace, includes the earlier 10-page run `p5-persist-20261201T171517Z`): `fetch_attempts` 50, `page_observations` 50,
`page_versions_by_url` 50, `page_revisions_by_url` 37, `links_by_page_version` 1827, `navigation_by_link_v2` 357, `outbox` 177,
**9 durable review candidates for `filmhub.test`** (mirror-one 5, mirror-two 3, mirror-three 1; confidence 0.4, status `new`, `external_strict`).
`media` is 0: movie pages link to mirrors and streams, not to media files, and mirrors are not followed unless a candidate is admitted.
NitKit's independent read-back of these rows: see the Phase 5 report.

**Not covered / limits.** Interrupted streams beyond the `broken` mirror's `too_large` outcome; a page-modification campaign (needs admin edits to
FilmHub); streaming players and popups end to end (covered by the Phase 4 and contract tests); media discovery persistence (no media
rows were produced); the 3 `http_error` pages were not individually compared to the truth's expected failures; precision/recall figures here
are **per link category on this synthetic site** and say nothing about real piracy sites. FilmHub's truth is deterministic and
session-independent in this mode (`seed 12345`), which this comparison relies on.

