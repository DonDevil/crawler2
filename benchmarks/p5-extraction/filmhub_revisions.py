"""Revision-rule check on FilmHub pages with KNOWN synthetic edits (Phase 5, C.4).

NOT real-world precision. The 2026-09 benchmark (``pairs.py``, 53 hand-labelled real page pairs) could not
be re-run: its corpus is not on disk and recapturing needs public crawling. This script measures what the
current rule (``new revision <=> normalized hash changed``) does on FilmHub pages that are (a) identical,
(b) edited only in ways a reader never sees or that are volatile by nature, (c) edited in ways a reader
sees or follows. The expected label of each edit is the author's design assumption, stated in ``EDITS``.
It also fetches each page twice for real (two sessions) and reports how often FilmHub's own per-session
variation changes the hash, without labelling it. FilmHub ground truth is unavailable (no credentials).

    python -I benchmarks/p5-extraction/filmhub_revisions.py OUT.json    # ~22 requests to the LAN server
"""

from __future__ import annotations

import http.client
import json
import re
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from antipiracy_contracts.models.web import UrlRef

from crawler2.extraction.extract import extract

IP = "192.168.29.136"
PAGES = 10


def get(host: str, path: str) -> bytes:
    c = http.client.HTTPConnection(IP, 80, timeout=10)
    c.request("GET", path, headers={"Host": host, "User-Agent": "crawler2-p5-revisions"})
    body = c.getresponse().read()
    c.close()
    return body


def digests(url: str, body: bytes) -> dict[str, str]:
    h = extract(body, page=UrlRef.of(url), content_type="text/html").hashes
    return {
        "normalized": str(h.normalized),
        "visible": str(h.visible_text),
        "links": str(h.link_set),
        "media": str(h.media_set),
        "structural": str(h.structural),
    }


def sub(pattern: str, repl: str, count: int = 1) -> Callable[[str], str]:
    return lambda s: re.sub(pattern, repl, s, count=count, flags=re.S | re.I)


# (name, expected_change, transform). expected_change is the READER-visible expectation (True = a reader would
# call it a changed page). The revision digest is normalized visible text + media set (hashing.normalized_digest);
# titles, images, link targets and structure have their own hashes but do NOT decide a revision. Edits marked
# BY_DESIGN below therefore show up as "fn" although the rule behaves as specified.
EDITS: list[tuple[str, bool, Callable[[str], str]]] = [
    ("identical", False, lambda s: s),
    ("whitespace_reindent", False, lambda s: re.sub(r">\s+<", ">\n   <", s)),
    (
        "html_comment_timestamp",
        False,
        lambda s: s.replace("</body>", "<!-- built 2026-12-01T10:11:12Z -->\n</body>"),
    ),
    (
        "inline_script_body_changed",
        False,
        sub(r"(<script(?![^>]*src)[^>]*>)(.*?)(</script>)", r"\1/* nonce 8f3a */\2\3"),
    ),
    (
        "hidden_token_value_changed",
        False,
        lambda s: re.sub(
            r'(<input[^>]*type="hidden"[^>]*value=")[^"]*(")', r"\1rotated-token-9c1d\2", s
        ),
    ),
    (
        "attribute_order_swapped",
        False,
        lambda s: re.sub(r'<a href="([^"]+)" class="([^"]+)"', r'<a class="\2" href="\1"', s),
    ),
    ("title_text_changed", True, sub(r"(<title>)(.*?)(</title>)", r"\1\2 (Extended Cut)\3")),
    (
        "body_paragraph_changed",
        True,
        sub(
            r"(<p[^>]*>)([^<]{20,})(</p>)",
            r"\1A completely different synopsis was published today.\3",
        ),
    ),
    (
        "new_link_added",
        True,
        lambda s: s.replace("</body>", '<a href="/movie/new-added-entry">New entry</a></body>'),
    ),
    ("link_removed", True, sub(r'<a [^>]*href="[^"]*/movie/[^"]+"[^>]*>.*?</a>', "")),
    (
        "link_target_changed_same_text",
        False,
        sub(r'(<a [^>]*href=")([^"]*/movie/)([^"]+)(")', r"\1\2other-\3\4"),
    ),
    (
        "new_image_added",
        True,
        lambda s: s.replace("</body>", '<img src="/static/images/new-poster.jpg" alt="x"></body>'),
    ),
]


BY_DESIGN = {"title_text_changed", "new_image_added"}  # not part of the revision digest


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "filmhub_revisions.json")
    sitemap = get("filmhub.test", "/sitemap.xml").decode("utf-8", "replace")
    movies = sorted({u for u in re.findall(r"<loc>([^<]+)</loc>", sitemap) if "/movie/" in u})[
        :PAGES
    ]
    requests = 1
    table: dict[str, Counter[str]] = {name: Counter() for name, _, _ in EDITS}
    natural: Counter[str] = Counter()
    natural_components: Counter[str] = Counter()
    for url in movies:
        path = re.sub(r"^https?://[^/]+", "", url)
        first = get("filmhub.test", path)
        second = get("filmhub.test", path)
        requests += 2
        d1, d2 = digests(url, first), digests(url, second)
        changed = d1["normalized"] != d2["normalized"]
        natural["changed" if changed else "unchanged"] += 1
        for comp in ("visible", "links", "media", "structural"):
            if d1[comp] != d2[comp]:
                natural_components[comp] += 1
        text = first.decode("utf-8", "replace")
        for name, expected, fn in EDITS:
            edited = fn(text).encode("utf-8")
            applied = edited != first or name == "identical"
            changed = digests(url, edited)["normalized"] != d1["normalized"]
            if not applied:
                table[name]["not_applicable"] += 1
                continue
            table[name][
                "tp" if expected and changed else "fn" if expected else "fp" if changed else "tn"
            ] += 1
    totals = Counter()
    for c in table.values():
        totals.update(c)
    by_design_fn = sum(table[n]["fn"] for n in BY_DESIGN)
    totals["fn_by_design"] = by_design_fn
    totals["fn"] -= by_design_fn
    precision = (
        totals["tp"] / (totals["tp"] + totals["fp"]) if totals["tp"] + totals["fp"] else None
    )
    recall = totals["tp"] / (totals["tp"] + totals["fn"]) if totals["tp"] + totals["fn"] else None
    result = {
        "pages": len(movies),
        "http_requests": requests,
        "synthetic_edits": {k: dict(v) for k, v in table.items()},
        "fn_by_design": sorted(BY_DESIGN),
        "synthetic_totals": dict(totals),
        "precision": precision,
        "recall": recall,
        "natural_refetch": {
            "pairs": dict(natural),
            "components_that_differed": dict(natural_components),
        },
    }
    out.write_text(json.dumps(result, indent=1))
    print(json.dumps({k: v for k, v in result.items() if k != "synthetic_edits"}, indent=1))
    for name, c in table.items():
        print(f"  {name:30s} {dict(c)}")


main()
