# Strict navigation (Internal / External Strict Mode)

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
* **Loops**: a repeated URL ends the chain (`redirect_error`, `stop_reason=redirect_loop`). Under a policy
  the global `max_redirects` is not applied; the total timeout (`workers.fetch.total_timeout_s` /
  `browser.navigation_timeout_s`) bounds a runaway chain.

## Link classification (`crawler2/extraction/linkclass.py`)

`classify_link(target, source_url=, relation=, anchor_text=, nofollow=, internal=)` →
`LinkClassification(kind, confidence, reasons)`; kinds: `internal_navigation`, `candidate_download`,
`media`, `advertisement`, `tracker`, `shortener`, `external_navigation`, `unknown`.

Evidence used (all carried by the existing `urls.discovered` contract): target URL, relation, anchor
text, `nofollow`, whether source/target are in the allowed domains. Rules, in order: (1) ad / tracker /
shortener host-label or path patterns and a short list of public shorteners always win; (2) media by
extension/manifest; (3) a **candidate download** needs a real anchor on an *allowed-domain* page and
score ≥ 0.5: download-intent anchor text (+0.5), a `download|dl|mirror|getfile` path segment (+0.4),
download query parameter (+0.1); external `nofollow` links never qualify; (4) otherwise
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
[fetch-workers.md](fetch-workers.md#browser-strict-navigation-enforcement). A refused or exhausted main
navigation is `policy_blocked` / `redirect_budget_exhausted`; a script navigation blocked *after* the page loaded
leaves the page result `ok` with the block recorded in the `NavigationRecord`.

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

Store: `ScyllaStorage.navigation` (`ScyllaNavigationRepository`, schema V008–V010; design and attempt identity:
[p02-storage/navigation.md](../phases/p02-storage/navigation.md)).

| Step | State |
|---|---|
| `StorageRecorder.record` → `navigation.record(result.navigation, recorded_at=<record.finished_at, tz kept>, fetch_attempt_id=attempt.fetch_attempt_id)` after the attempt is stored; only when `result.navigation` is not None; `build_recorder` passes `storage.navigation` | **Implemented** |
| Call semantics (attempt id, own completion time, timezone, no call without navigation / for non-attempts, error handling, `to_dict()` includes `resume_url`/`charged_url`) | **Unit-tested** (`tests/unit/crawlers/test_recorder_navigation.py`, fake store) |
| Real Scylla (test keyspace, Docker network of one host): exact `status` and all Phase 3 fields read back, same-attempt replay converges, distinct attempts at the same millisecond both survive | **Integration-tested** (`tests/integration/crawlers/test_navigation_persistence.py`, `tests/integration/storage/test_navigation.py`) |
| Across machines over TLS + authentication | **Not verified** (see Known limitations) |

Failure semantics: a `StorageError` from the navigation store **propagates** — the runtime defers the task (target not
charged) and the re-fetch is a new attempt with its own id and `finished_at`. Consequently the earlier attempt row can
exist **without** its navigation row (there is no outbox/retry of the original record). An `InvalidRecordError` (empty
identity such as `origin_domain`; can never succeed) is logged as `navigation_record_invalid` and dropped so the task is
not re-fetched forever; the attempt stays recorded. The crawler always supplies `fetch_attempt_id`, so identity is the
attempt id, never a regenerated value. Link-admission blocks (links never queued) are only logged and counted.

## Known limitations and open dependencies

Phase 3 is **not** production-ready. Nothing below is hidden elsewhere.

1. **Persistence is wired and integration-tested on one host, but not verified across machines** (TLS + auth) —
   see [Persistence status](#persistence-status); a storage failure can leave an attempt without its navigation record.
2. **Non-strict browser SSRF gap (pre-existing, not fixed).** Chromium does not re-route redirect hops after
   `route.continue_()`, so the non-strict browser path (`_PageObserver.route` → `route.continue_()`,
   `crawlers/browser.py`) SSRF-checks only the first URL of a redirect chain. Strict mode closes this *only for strict
   fetches*. Acceptance criteria for a fix: a main-frame and a sub-resource redirect to a loopback/link-local/metadata
   address from an allowed first URL is refused before any request to the target (test with a local server that records
   what it receives); no change for non-redirecting pages.
3. **Shortener-wrapped downloads** (e.g. FilmHub `shortlink-*`) are classified `shortener` and cannot start a traversal.
   Conservative by design; whether and how to allow them is an open policy decision. Any proposal must keep original
   page provenance, the stable `link_id`, the per-link hop budget (the shortener hop counts), SSRF, the policy and
   external-destination isolation.
4. **Crash progress**: hops spent inside a crashed attempt are not persisted and are re-walked on retry; a
   runtime-generated timeout writes no progress.
5. **Popups**: a popup's own redirect chain is not followed (its first request is policed and charged).
6. **Static configuration**: restart workers and the admission process after any change.
7. **Browser cost**: strict browser fetches use a fresh context and `route.fetch` for every request — slower and heavier
   than the pooled path; size strict browser pools accordingly. SSRF in the browser is a check, not a pin.
8. **Classification evidence** is limited to the `urls.discovered` contract (URL, relation, anchor text, `nofollow`,
   scope); JS-generated links and countdown pages are not interpreted; a missed candidate is simply not followed.
9. **Control Center** has no strict-mode fields; Selenium is not implemented; Tor browser is not covered.
10. **Unverified**: any two-machine operation (shared Redis, Scylla over the network), Scylla/MinIO-dependent integration,
    the full test suite, and a full FilmHub qualification (only a targeted smoke test exists).
