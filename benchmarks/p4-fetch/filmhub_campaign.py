"""Bounded FilmHub qualification (<=10 pages, <=150 requests; LAN synthetic; names resolve via the
host's existing resolver). Usage: python -I benchmarks/p4-fetch/filmhub_campaign.py OUT.json"""

import asyncio
import collections
import json
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from antipiracy_contracts.models.web import UrlRef

from crawler2.core.configuration.settings import BrowserSettings, HttpFetchSettings, StrictMode
from crawler2.crawlers.browser import BrowserFetcher
from crawler2.crawlers.model import FetchRequest
from crawler2.crawlers.policy import LinkClass, NavigationPolicy, Provenance
from crawler2.extraction.linkclass import classify_link

HTTP = HttpFetchSettings(ssrf_allowed_networks=["192.168.29.136/32"])
SET = BrowserSettings(navigation_timeout_s=10, settle_s=0.5, contexts=1, blocked_resource_types=[])
ALLOWED = ["filmhub.test"]
PAGES = REQS = 0
PAGE_CAP, REQ_CAP = 10, 150
ledger = []


class P(HTMLParser):
    def __init__(s):
        super().__init__()
        s.links = []
        s.cur = None

    def handle_starttag(s, t, a):
        a = dict(a)
        if t == "a" and a.get("href"):
            s.cur = dict(href=a["href"], rel=a.get("rel") or "", text="")
            s.links.append(s.cur)

    def handle_data(s, d):
        if s.cur is not None:
            s.cur["text"] += d

    def handle_endtag(s, t):
        if t == "a":
            s.cur = None


def fetch(label, url, mode=None, prov=None):
    global PAGES, REQS
    assert PAGES < PAGE_CAP and REQS < REQ_CAP, "budget exhausted"
    pol = NavigationPolicy.build(mode, ALLOWED, 3) if mode else None
    f = BrowserFetcher(SET, HTTP, policy=pol)

    async def run():
        await f.start()
        try:
            return await f.fetch(FetchRequest(url, UrlRef.of(url).url_id, provenance=prov))
        finally:
            await f.close()

    r = asyncio.run(run())
    PAGES += 1
    n = r.render.requests if r.render else 0
    REQS += n
    nav = r.navigation
    ledger.append(
        dict(
            label=label,
            url=url,
            mode=str(mode),
            outcome=str(r.outcome),
            requests=n,
            aborted=r.render.requests_aborted if r.render else None,
            status=nav.status.value if nav else None,
            stop=nav.stop_reason if nav else None,
            hops=nav.external_hops_consumed if nav else None,
        )
    )
    print(label, ledger[-1]["outcome"], "req", n, "nav", ledger[-1]["status"], ledger[-1]["stop"])
    return r


def links(r, base):
    p = P()
    p.feed((r.body or b"").decode("utf-8", "replace"))
    out = []
    for l in p.links:
        u = urljoin(base, l["href"])
        if urlsplit(u).scheme not in ("http", "https"):
            continue
        c = classify_link(
            u,
            source_url=base,
            anchor_text=l["text"].strip(),
            nofollow="nofollow" in l["rel"],
            internal=frozenset(ALLOWED),
        )
        out.append((u, l["text"].strip(), "nofollow" in l["rel"], c))
    return out


cat = fetch("catalogue_nonstrict", "http://catalog.filmhub.test/")
cl = links(cat, "http://catalog.filmhub.test/")
movies = sorted({u for u, _, _, c in cl if "/movie" in urlsplit(u).path})[:5]
print("movies", movies)
kinds = collections.Counter()
allx = []
for u, t, nf, c in cl:
    kinds[c.kind.value] += 1
mirror = None
shortener = None
ad = None
review = []
for i, m in enumerate(movies):
    r = fetch(f"movie{i}_nonstrict", m)
    for u, t, nf, c in links(r, m):
        kinds[c.kind.value] += 1
        allx.append((u, t, nf, c))
        host = urlsplit(u).hostname or ""
        if not host.endswith("filmhub.test"):
            if c.kind.value == "review_candidate":
                review.append((u, c.kind.value, c.confidence))
            if c.kind.value == "shortener" and not shortener:
                shortener = u
            if c.kind.value in ("advertisement", "ad") and not ad:
                ad = u
            if c.kind.value not in ("shortener", "advertisement", "ad", "tracker") and not mirror:
                mirror = u
print("kinds", dict(kinds))
print(
    "external",
    collections.Counter(
        (urlsplit(u).hostname, c.kind.value, nf)
        for u, t, nf, c in allx
        if not (urlsplit(u).hostname or "").endswith("filmhub.test")
    ),
)
print("review", review[:5])
print("mirror", mirror, "short", shortener, "ad", ad)


def cand(u):
    return Provenance(
        link_id="lnk_fh",
        origin_page_url=movies[0],
        link_url=u,
        link_class=LinkClass.CANDIDATE_DOWNLOAD,
        origin_domain="filmhub.test",
    )


for label, u in (("mirror", mirror), ("shortener", shortener), ("ad", ad)):
    if not u:
        print("no", label)
        continue
    for m in (StrictMode.INTERNAL_STRICT, StrictMode.EXTERNAL_STRICT):
        if PAGES < PAGE_CAP:
            fetch(f"{label}_{m.value}", u, m, cand(u))
print("TOTAL pages", PAGES, "requests", REQS)
json.dump(
    dict(kinds=kinds, ledger=ledger, pages=PAGES, requests=REQS, review=review[:10]),
    open(sys.argv[1] if len(sys.argv) > 1 else "filmhub_result.json", "w"),
    default=str,
    indent=1,
)
