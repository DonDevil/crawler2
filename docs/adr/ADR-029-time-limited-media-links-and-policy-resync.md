# ADR-029 — Time-limited media links, and re-admission of policy-refused pages

Status: Accepted (2026-12-12). Amends P8-D7 (no re-request after `encode.failed`) for one
failure class. Contract 1.1 → **1.2** (additive). ADR-013, ADR-024, ADR-025 and every stored
record are unchanged.

## Context

A moviesda37.com crawl found 0 media. Three causes (verified in the logs and the code):

1. Download links (`download.php?dl=<base64>&hash=…&exp=…`) expire 300 s after the page that
   listed them was fetched. The media reader waits `events.relay_settle_s` (600 s, ADR-013)
   before it sees them, so every probe ran on a dead link (101 of 101 `not_media`).
2. A media was keyed by `MediaId.of_locator(whole URL)`: every visit minted a new link and so a
   new media id; an id could not be probed or encoded after its link died.
3. A page refused by crawl policy completes its task without a request, and the admission revisit
   gate then answered `recent` for 24 h. After the policy was fixed those pages stayed unfetched.

## Decision

**Identity and link are separate (contract 1.2).** `Media.locator` stays the identity;
`Media.fetch` (optional, omitted from the wire when equal) is the address to download from.
`media.locator_ignore_params` (default `exp, expires, hash, sig, signature, token`; a base64 `dl`
payload is keyed by its `path`) names the per-visit values left out of the identity. An empty
list restores the old identity, and media already stored keep their ids. `EncodeFailure` gains
`source_expired`.

**A fresh link is taken just before use.** The probe and hash workers re-read the page that
listed the link (`Job.referer`) and use the link whose stable locator matches
(`media/refresh.py`); a page that no longer lists the file leaves the old link in place.

**Expired at the fingerprinter** (`encode.failed` / `source_expired`, `retryable=false`: the same
link cannot succeed). The fingerprinter downloads `fetch` (falling back to `locator` for older
requests), keys its sources by it, and reports a 401/403/410 on a link whose own `exp` has passed
as `source_expired`. The registry then renews the request (`media/renew.py`): it re-reads the
page, replaces the claim's `encode.requested` in place under a conditional update on the previous
`event_id` (exactly one winner, no schema change, the sweeper re-emits if the process dies), and
emits it again. This is the amendment to P8-D7. Bounds: `media.max_link_renewals` per content per
24 h, only for a failure that answers the claim's current request, never when the page no longer
lists the file.

**Policy refusals do not use up the revisit window.** On `policy_blocked` /
`redirect_budget_exhausted` the recorder moves the URL's `last_admitted_at` back so it can be
admitted again `discovery.blocked_retry_s` (900 s) after the refusal (only ever earlier).

**A changed policy re-admits what it refused.** At `crawler2-discover seeds` start the policy
fingerprint (mode, allowed domains, external hops, review leads, redirects) is compared with the
one in Redis (`{ns}:discovery:policy`); on a difference the refused pages of the allowed domains
are re-admitted and the marker is written afterwards. The first start only records a baseline.
`crawler2-discover policy-sync [--apply]` does the same by hand, `requeue` targets domains/jobs.

## Consequences

- Nothing is deleted or rewritten; the Redis marker is not a fact (losing it costs one skipped
  automatic pass). No Scylla schema change; the only new statement is a conditional `UPDATE` of
  `encode_claims` and an `UPDATE` of `url_admission.last_admitted_at`.
- Media seen before this change keep their old ids; new sightings of the same file get a stable
  id, so the same file may exist under both until the old record ages out.
- The fingerprinter pins contract 1.2.0. A 1.1 fingerprinter ignores `fetch` and downloads the
  stable locator, which fails exactly as it did before.
- The settle delay is unchanged; refresh makes it harmless for these links. Shortening it stays a
  separate decision (check `outbox_late_rows_total` first).
