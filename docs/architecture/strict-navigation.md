# Strict navigation (Internal / External Strict Mode)

Current-state description. Status: **off by default**; implemented on the HTTP, Tor and browser
fetch paths, link admission and the Redis task lifecycle. Persistence of `NavigationRecord` in
Scylla is **not** implemented (contract only, below).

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

`Admission.context = TaskContext(key=link_id, payload=Provenance.to_json())`.

1. admit: task id `url_id~sha256(link_id)[:16]` (plain tasks keep `url_id`); same link → `duplicate`/`merged`,
   same URL with another link → a separate task. Payload stored in the task hash field `ctx`.
2. claim: `Claim.context` (payload), `Claim.task_id`, `Claim.url_id` (real URL id).
3. runtime: parses the context (unreadable → `policy_blocked`, never run unrestricted); request URL is
   `provenance.resume_url or claim.url`.
4. fetch evolves the provenance (hops consumed, `charged_url`) and returns it in `FetchResult.navigation`.
5. `fail`/`defer` write `navigation.resume_provenance()` back (`context=`); a retry therefore continues at
   the failed hop with the consumed hops and does not charge that hop again. Only the lease owner can
   write it (stale tokens are ignored).
6. crash/lease expiry: the context as of the **last write** survives; hops spent inside the crashed attempt
   are not persisted, so the retry re-walks the chain from the last persisted state (same `link_id`,
   same ceiling; the budget is never larger, but progress inside a crashed attempt is repeated).
7. external destinations are never admitted as tasks; ordinary crawling is unaffected (no context, no extra
   Redis round trip: one extra `HSET` only for contextual tasks).

## Browser enforcement (`crawlers/browser.py`)

With a policy, each fetch gets a **dedicated Chromium context** (`BrowserPool.page(setup=…)`): hooks are
installed on the context **before any page exists**, so popups and new tabs are covered from their first
request; `service_workers="block"`; `accept_downloads=False` (a download-starting navigation is still
gated as a navigation); the context is closed after the fetch.

* Every request passes SSRF and the policy before it leaves the browser (`route.abort("blockedbyclient")`
  otherwise). Main-frame navigations (initial, redirects, JS `location`, meta refresh, popups, new tabs)
  are charged via `NavigationTracker.check`; everything else (scripts, XHR, images, sub-frames,
  websockets) is screened read-only: in-scope hosts, plus, during a candidate traversal, the destination's
  own host. Third-party sub-resources are blocked.
* **Redirects**: Chromium follows redirects after `route.continue_()` *without* calling the route again
  (verified; this also affects the non-strict browser path, see Known limitations). In strict mode the
  response is fetched with `max_redirects=0`: a sub-resource chain is followed hop by hop with every hop
  screened; a main-frame redirect is aborted and re-issued as a new policy-checked `goto` of the target.
* **Popups**: a popup's first request has no frame yet and is treated as a new page's main-frame
  navigation. Ad/tracker/shortener-looking popups are blocked even inside a traversal
  (`popup_not_candidate_download`); a non-ad popup is allowed only for a candidate traversal and is
  charged. A popup's own redirect chain is not followed (the popup is closed).
* Result: a refused or exhausted main navigation is `policy_blocked` / `redirect_budget_exhausted`;
  a script-initiated navigation blocked *after* the page loaded leaves the page result `ok` with the block
  recorded in `NavigationRecord`.

## Configuration

```
CRAWLER2_WORKERS__FETCH__STRICT__MODE=internal_strict|external_strict    # unset = off
CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=isaidub.com,isaidub.net
CRAWLER2_WORKERS__FETCH__STRICT__MAX_EXTERNAL_REDIRECT_HOPS=3            # external_strict only
CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS=192.168.29.136/32         # local test only; refused when environment=prod
```
Read once at process start by `crawler2-worker` (http, tor and browser pools) and `crawler2-discover admit`;
**restart workers and the admission process after a change**, and set the same values on both (the
admission copy only stamps `strict_mode`/ceiling into provenance; the worker's value is what is enforced).
The mode needs ≥ 1 allowed domain (validated at start).

## `NavigationRecord` (`FetchResult.navigation`, `to_dict()`)

Crawler-side persistence contract (JSON-safe, `v: 1`); **no Scylla schema exists for it yet** — the table
design is to be agreed with the Scylla owner. Fields: identity `link_id` (primary key candidate with
`started_at`), `origin_domain`, `origin_page_url`, `link_url`, `link_class`, `link_kind`,
`classification_confidence`, `chain_id`; policy `mode`, `max_external_hops`, `external_hops_consumed`;
`surface` (`http`|`browser`); `status` (`success`, `budget_exhausted`, `policy_blocked`, `fetch_failed`,
`timeout`, `redirect_loop`, `ssrf_blocked`); `stop_reason`; `last_fetched_url`; `blocked`
`{source_url, destination_url, source_domain, destination_domain, verdict}`; `pending_url`;
`started_at`, `finished_at`; `steps[]` `{url, disposition (fetched|blocked|failed), verdict, reason,
status, external, hops_consumed, at}` (≤ 300). A blocked destination has `status=null` and is never marked
fetched. Needed for retries: `provenance` + `pending_url`/`last_fetched_url` (already carried by the Redis
context). Needed for audit: everything above. Link-admission blocks (links never queued) are only logged and
counted today.

## Known limitations

* Not persisted (Scylla), no Control Center fields, settings are static (restart).
* Candidate classification is conservative and evidence-limited (anchor text, URL, scope); JS-generated links
  and countdown flows are not interpreted; a missed candidate is simply not followed.
* A crash loses hops spent inside the crashed attempt (re-walked on retry); a timeout produced by the runtime
  (not the fetcher) writes no progress.
* Browser: SSRF is a check, not a pin (Chromium resolves again); strict mode fetches documents through
  Playwright's request API (`route.fetch`), so strict browser fetches are slower and use Playwright's network
  stack for the HTTP exchange; popup redirect chains are not followed; Selenium is not implemented.
* **Pre-existing, outside strict mode**: because Chromium does not re-route redirect hops after
  `route.continue_()`, the *non-strict* browser path's SSRF check sees only the first URL of a redirect chain.
  Not changed here; recorded for follow-up.
