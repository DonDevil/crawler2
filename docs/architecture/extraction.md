# Extraction & page intelligence (current state)

> The measurement scripts and result files named below were removed from the repository with the benchmark folders; the figures are kept as recorded.

Extraction turns a recorded response body into **page facts**: links,
media references, metadata, a hash set and the page's revision. Full
design, measurements and exit gates:
P5 phase documents.
Decision: [ADR-020](../adr/ADR-020-page-revisions.md) (page revisions,
`page.changed`, contract 1.1).

```
 P4 recorder ── page.observed (outbox → relay → Redis stream) ──► crawler2-extract
                                                                   │ IdempotentConsumer (observation_id)
                                                                   ▼
                         eligible? 2xx · HTML · snapshot     ─ no ─► counted, done
                                                                   │
                  extract for this raw page_version stored? ─ yes ─► reuse (no GET, no parse)
                                                                   │ no
                                         ObjectStore.get(snapshot) → parse_page (ONE selectolax parse)
                                                                   ▼
            one tree walk → links · media · metadata · script/text literals · visible/normalized text · shape
                                                                   ▼
                                       PageExtract (pure) + hashes + revision_id
                                                                   ▼
   LinkRepository (+urls.discovered) → UrlRepository → page_extracts (commit marker)
   → page_revisions_by_url sighting (+page.changed if new, +media.discovered) → snapshot_retention
```

## Identities

| Level | ID | Changes when |
|---|---|---|
| raw page version (P1) | `PageVersionId(final url, body digest)` | any byte changes |
| page revision (P5, ADR-020) | `PageRevisionId(final url, normalization scheme, normalized digest)` | the normalized content changes |

A revision row is created on the first sighting of a normalized state;
later sightings move only `last_seen` (latest-wins cells). A revert to an
earlier state re-sights the old revision.

## Hash set

`raw` (exact bytes), `normalized` (decides revisions: visible main-content
text, NFKC + casefold, plus the media set), `visible_text`, `link_set`,
`media_set`, `structural` (preorder `depth:tag`). Each is a tagged,
versioned SHA-256; definitions in the design §9.

## Guarantees

- **Single parse.** `crawler2/extraction/parse.py` is the only module that
  constructs a parser; a test proves one construction per page and one
  tree seen by every extractor.
- **Pure extraction.** No network, Redis, Scylla or clock in
  `extract()`. Page JavaScript is never executed and extracted URLs are
  never fetched.
- **Target independent.** Nothing is keyed by, or reads, a target.
- **Idempotent and multi-host safe.** Any number of consumers share one
  group; redelivery, replay and concurrent first sightings converge on
  the same rows; duplicate `page.changed` events carry one idempotency key.
- **Policy-free.** URL identity is P1 canonical v1. Link admission
  (`LinkPolicy`) and extra normalization rules (`NormalizationRules`)
  are hooks for P6, defaulting to allow-all and the baseline scheme.
- **Nothing is deleted.** P4 stores every body; P5 records an archival
  decision per (snapshot, observation). Garbage collection is deferred.

## Running it

```bash
crawler2-extract                 # long-running consumer of page.observed
crawler2-extract --exit-when-idle 3
```

Configuration: `extraction.*` (`consumer_group`, `batch_size`,
`block_ms`, `claim_idle_ms`, `archival_sample_rate`). Metrics are prefixed
`p5_` (implementation doc §6).

## Phase 5 revision-rule remeasure (2026-12-01, Dhanush-Ubuntu)

**What this is and is not.** The P5 benchmark (53 hand-labelled *real* page pairs, precision 1/23 because one site's rotating
widget changed the text) could not be repeated: its corpus is not on disk (only labels and digests are committed) and
recapturing it would mean crawling public sites. FilmHub ground truth is unavailable (no credentials). So the rule was
checked on FilmHub pages with **known synthetic edits** instead. This is a unit-level check of the rule against
author-defined expectations, **not a real-world precision figure, and it does not replace or supersede the 1/23 result**.
Hash semantics were not changed.

Rule under test: a new revision is created exactly when the normalized digest changes, and
`normalized_digest = normalized visible text + media set` (`hashing.normalized_digest`). Titles, images, link targets and DOM
structure have their own hashes (`link_set`, `structural`, ...) but **do not decide a revision**.

`benchmarks/p5-extraction/filmhub_revisions.py`, result `benchmarks/p5-extraction/results/filmhub-revisions-2026-12-01-dhanush-ubuntu.json`,
crawler `a694bf1`, 10 FilmHub movie pages (21 plain HTTP requests, one run):

| Check | Result |
|---|---|
| Same page fetched twice in two real sessions | **10/10 unchanged** (no component hash differed): FilmHub's per-session variation does not touch movie-page text/media |
| Edits that a reader never sees or that are volatile (identical copy, re-indented whitespace, HTML comment with a timestamp, inline `<script>` body, attribute order, link target changed with the same anchor text; hidden token value changed — applicable on 1 page only) | **61 true negatives, 0 false positives** |
| Edits a reader sees as a content change (paragraph text rewritten, a link with new text added, a link removed) | **30/30 detected** |
| Title-only edit; an added `<img>` (poster) | **20/20 not detected: by design**, these are outside the revision digest; whether they should create revisions is a product decision, not changed here |
| Not applicable (edit found nothing to change) | 9 (hidden-token edit; those pages have no hidden input) |

Reading it: on this controlled set the rule has no false positives for volatile edits and misses only what its definition
excludes. Limits: ten pages from one synthetic site; edits are mine; a real site's volatility (the cause of the old 1/23)
is exactly what this does not model. The real-world precision question stays **open** until a labelled pair set can be
captured legitimately (for example against FilmHub with ground truth, or an approved real corpus).


## Title-only edits: metadata change records (V016, Phase 5)

The revision id is decided by the normalized body text plus the media set; `<head>` is excluded, so a title-only edit
re-sights the same content revision and never creates one. What changed is kept separately:

* `page_metadata_current (url_id, field)`: the last observed value, the baseline of the next comparison (NULL value = observed
  absent, no row = never observed). The first observation only sets the baseline. An observation older than the baseline never replaces it.
* `page_metadata_changes ((url_id, field), observed_at DESC, observation_id)`: one immutable row per observed change with old and new
  value, observed time, observation and page-version provenance, previous observation, extractor/normalization and the content revision
  that was current at that observation. The key includes the observation id, so a replay rewrites the same row; an identical transition seen
  again in a later observation (A→B→A→B) is a new fact. Rows are never updated or deleted by the crawler.
* A genuine content change still goes through the revision mechanism; if the title also changed, both are recorded and the change row links
  to the new revision. The write happens in `PageIntelligenceService` after the sighting (`metadata=` sink); a failure propagates so the
  event is redelivered.
* Concurrency: the baseline moves by a conditional write (`IF observation_id = <read>`); the loser re-reads and re-decides, an older
  observation never replaces a newer baseline. The baseline keeps the value it replaced, so a redelivered event for the observation that
  set it rewrites its change row (crash between the baseline write and the row write is repaired). Residual: if a *later* observation
  overwrites the baseline before that redelivery, the earlier change row is not recoverable (crash-only window). Values are capped at 1000
  characters (the extractor already bounds titles to its text limit).
* Deployment: V016 must be applied (NitKit) before this code reaches a live extraction worker; grants are keyspace-level.
