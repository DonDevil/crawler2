"""Bounded FilmHub qualification campaign with ground truth (Current Phase 5, D.1-D.4).

Compares what the crawler's own fetchers, extractor and link classifier do with FilmHub (LAN-only, synthetic)
against FilmHub's ground-truth API. Phases (each bounded, each recorded):

  discovery  all movie pages through the HTTP fetcher + extractor: status vs truth, link discovery per mirror
             link style, classification of every external link against the truth host categories
  browser    a sample of movie pages through the real browser pool (egress guard on): the same discovery
             comparison after JavaScript ran
  traverse   a sample of mirror entries followed by the HTTP fetcher under ``external_strict`` as candidate
             downloads: entry/final status and outcome vs the truth's expected behaviour

Truth is read from the admin API with credentials from the gitignored ``secrets/filmhub/admin.env`` (never printed).
The exact number of requests the crawler sent comes from FilmHub's own request ledger (user agent filter).

    python -I benchmarks/p5-filmhub/campaign.py OUT.json [--discovery N] [--browser N] [--traverse N]
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import http.client
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from antipiracy_contracts.models.web import UrlRef

from crawler2.core.configuration.settings import (
    BrowserSettings,
    HttpFetchSettings,
    StrictMode,
)
from crawler2.crawlers.browser import BrowserFetcher
from crawler2.crawlers.http import HttpFetcher
from crawler2.crawlers.model import FetchRequest
from crawler2.crawlers.policy import (
    LinkClass,
    NavigationPolicy,
    Provenance,
    link_id_for,
)
from crawler2.extraction.extract import extract
from crawler2.extraction.linkclass import classify_link

IP = "192.168.29.136"
UA = "crawler2-p5-campaign"
SITE = "filmhub.test"
MAX_LEDGER_REQUESTS = 1500  # hard cap on crawler requests seen by FilmHub's own ledger


def _creds() -> str:
    kv = dict(
        ln.split("=", 1)
        for ln in (ROOT / "secrets/filmhub/admin.env").read_text().splitlines()
        if "=" in ln
    )
    return base64.b64encode(f"{kv['ADMIN_USERNAME']}:{kv['ADMIN_PASSWORD']}".encode()).decode()


AUTH = _creds()


def admin(path: str):  # type: ignore[no-untyped-def]
    c = http.client.HTTPConnection(IP, 80, timeout=20)
    c.request("GET", path, headers={"Host": "admin.filmhub.test", "Authorization": f"Basic {AUTH}"})
    r = c.getresponse()
    body = r.read()
    c.close()
    if r.status != 200:
        raise RuntimeError(f"admin API {path} -> {r.status}")
    return json.loads(body)


def ledger_since(since_id: int) -> list[dict]:
    """Every request FilmHub saw from the crawler's machine since ``since_id`` (any user agent: Chromium
    sends its own), found via the client address of the rows that carry the HTTP fetcher's agent."""
    rows = admin(f"/api/requests?since_id={since_id}&limit=5000")
    ours = {r["client_ip"] for r in rows if r.get("user_agent") == UA}
    return [r for r in rows if r["client_ip"] in ours and r["host"] != "admin.filmhub.test"]


def ledger_max_id() -> int:
    rows = admin("/api/requests?limit=1")
    return int(rows[0]["id"]) if rows else 0


def host_categories(hosts: dict) -> dict[str, str]:
    cat: dict[str, str] = {}
    for kind, key in (
        ("mirror", "mirrors"),
        ("ad", "ads"),
        ("tracker", "trackers"),
        ("shortener", "shortlinks"),
        ("stream", "streams"),
    ):
        for h in hosts.get(key, []):
            cat[h] = kind
    cat[hosts["main"]] = "internal"
    cat[hosts["main_alias"]] = "internal"
    cat[hosts["catalog"]] = "internal"
    return cat


def flatten_urls(x: object, path: str = "") -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if isinstance(x, dict):
        for k, v in x.items():
            out += flatten_urls(v, f"{path}.{k}" if path else k)
    elif isinstance(x, list):
        for v in x:
            out += flatten_urls(v, path)
    elif isinstance(x, str) and x.startswith("http"):
        out.append((path, x))
    return out


def mirror_targets(m: dict) -> set[str]:
    return {u for u in (m.get("html_href"), m.get("dom_href"), m.get("shortlink_url")) if u}


def analyse_page(body: bytes, slug: str, truth: dict, cats: dict[str, str]) -> dict:
    page = f"http://{SITE}/movie/{slug}"
    ex = extract(body, page=UrlRef.of(page), content_type="text/html")
    targets = {ln.target.url for ln in ex.links}
    by_style: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0])  # [found, expected]
    for m in truth["expected_links"]["mirrors"]:
        want = mirror_targets(m)
        style = m["link_style"]
        by_style[style][1] += 1
        if want & targets or any(
            urlsplit(t).hostname == m["host"] and "/download/" in t for t in targets
        ):
            by_style[style][0] += 1
    kinds: collections.Counter[str] = collections.Counter()
    fp: list[str] = []
    for ln in ex.links:
        host = urlsplit(ln.target.url).hostname or ""
        true_cat = cats.get(host, "other")
        if true_cat == "internal":
            continue
        c = classify_link(
            ln.target.url,
            source_url=page,
            relation=ln.relation,
            anchor_text=ln.anchor_text,
            nofollow=ln.nofollow,
            internal=frozenset({SITE}),
        )
        kinds[f"{true_cat}->{c.kind.value}"] += 1
        if true_cat in ("ad", "tracker", "shortener") and c.kind.value in (
            "review_candidate",
            "candidate_download",
        ):
            fp.append(ln.target.url)
    return {
        "links": len(ex.links),
        "style": {k: v for k, v in by_style.items()},
        "kinds": dict(kinds),
        "false_positive_candidates": fp,
    }


def merge(rows: list[dict]) -> dict:
    style: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0])
    kinds: collections.Counter[str] = collections.Counter()
    fps = 0
    for r in rows:
        for s, (f, e) in r["style"].items():
            style[s][0] += f
            style[s][1] += e
        kinds.update(r["kinds"])
        fps += len(r["false_positive_candidates"])
    return {
        "pages": len(rows),
        "mirror_link_discovery_by_style": {
            s: {"found": f, "expected": e, "recall": round(f / e, 3) if e else None}
            for s, (f, e) in sorted(style.items())
        },
        "external_link_classification (true_category->predicted_kind)": dict(sorted(kinds.items())),
        "ad_tracker_shortener_predicted_as_candidate_or_review": fps,
    }


async def discovery(slugs: list[str], truths: dict, cats: dict[str, str]) -> dict:
    s = HttpFetchSettings(user_agent=UA, ssrf_allowed_networks=[f"{IP}/32"])
    f = HttpFetcher(s)
    await f.start()
    rows, status_bad = [], []
    try:
        for slug in slugs:
            url = f"http://{SITE}/movie/{slug}"
            r = await f.fetch(FetchRequest(url, UrlRef.of(url).url_id))
            t = truths[slug]
            want = 200 if t["enabled"] and t["available"] else 410
            if r.status != want:
                status_bad.append({"slug": slug, "expected": want, "got": r.status})
            if r.body and r.status == 200:
                rows.append(analyse_page(r.body, slug, t, cats))
    finally:
        await f.close()
    out = merge(rows)
    out["status_mismatches"] = status_bad
    out["pages_requested"] = len(slugs)
    return out


async def browser(
    slugs: list[str], truths: dict, cats: dict[str, str], click_discovery: bool = False
) -> dict:
    http_s = HttpFetchSettings(user_agent=UA, ssrf_allowed_networks=[f"{IP}/32"])
    b = BrowserFetcher(
        BrowserSettings(
            navigation_timeout_s=20,
            settle_s=1.0,
            contexts=2,
            blocked_resource_types=[],
            click_discovery=click_discovery,
        ),
        http_s,
    )
    await b.start()
    rows, reqs = [], 0
    try:
        for slug in slugs:
            url = f"http://{SITE}/movie/{slug}"
            r = await b.fetch(FetchRequest(url, UrlRef.of(url).url_id))
            reqs += r.render.requests if r.render else 0
            if r.body and r.status == 200:
                rows.append(analyse_page(r.body, slug, truths[slug], cats))
    finally:
        await b.close()
    out = merge(rows)
    out["browser_observed_requests"] = reqs
    out["pages_requested"] = len(slugs)
    return out


async def traverse(slugs: list[str], truths: dict) -> dict:
    s = HttpFetchSettings(user_agent=UA, ssrf_allowed_networks=[f"{IP}/32"])
    pol = NavigationPolicy.build(StrictMode.EXTERNAL_STRICT, [SITE], 3)
    f = HttpFetcher(s, policy=pol)
    await f.start()
    rows: list[dict] = []
    try:
        for slug in slugs:
            page = f"http://{SITE}/movie/{slug}"
            for m in truths[slug]["expected_links"]["mirrors"]:
                entry = m["entry_url"]
                prov = Provenance(
                    link_id=link_id_for(page, entry),
                    origin_page_url=page,
                    link_url=entry,
                    link_class=LinkClass.CANDIDATE_DOWNLOAD,
                    origin_domain=SITE,
                )
                r = await f.fetch(FetchRequest(entry, UrlRef.of(entry).url_id, provenance=prov))
                exp = m["expected"]
                first = r.redirects[0].status if r.redirects else r.status
                nav = r.navigation
                rows.append(
                    {
                        "movie": slug,
                        "mirror": m["index"],
                        "behaviour": m["behaviour"],
                        "expected_entry": exp.get("entry_status"),
                        "expected_final": exp.get("final_status"),
                        "observed_entry": first,
                        "observed_final": r.status,
                        "outcome": r.outcome.value,
                        "nav_status": nav.status.value if nav else None,
                        "stop_reason": nav.stop_reason if nav else None,
                        "hops": len(r.redirects),
                    }
                )
    finally:
        await f.close()
    by_beh: dict[str, dict[str, int]] = collections.defaultdict(
        lambda: {"n": 0, "entry_match": 0, "final_match": 0, "policy_blocked": 0}
    )
    for r in rows:
        b = by_beh[r["behaviour"]]
        b["n"] += 1
        b["entry_match"] += int(r["observed_entry"] == r["expected_entry"])
        b["final_match"] += int(r["observed_final"] == r["expected_final"])
        b["policy_blocked"] += int(r["nav_status"] == "policy_blocked")
    return {"traversals": len(rows), "by_behaviour": dict(sorted(by_beh.items())), "rows": rows}


def pick(slugs: list[str], n: int) -> list[str]:
    if n >= len(slugs):
        return slugs
    if n <= 0:
        return []
    step = len(slugs) / n
    return [slugs[int(i * step)] for i in range(n)]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--discovery", type=int, default=100)
    ap.add_argument("--browser", type=int, default=20)
    ap.add_argument("--traverse", type=int, default=20)
    ap.add_argument("--click-discovery", action="store_true")
    a = ap.parse_args()
    root = admin("/api/ground-truth")
    slugs = [m["slug"] for m in root["movies"]]
    cats = host_categories(root["hosts"])
    t0 = time.time()
    first_id = ledger_max_id()
    truths = {s: admin(f"/api/ground-truth/movies/{s}") for s in slugs}
    result: dict = {
        "campaign": time.strftime("p5-%Y%m%dT%H%M%SZ", time.gmtime()),
        "truth": {"seed": root["seed"], "config_hash": root["config_hash"], "movies": len(slugs)},
        "user_agent": UA,
    }
    result["discovery"] = await discovery(slugs[: a.discovery], truths, cats)
    if len(ledger_since(first_id)) > MAX_LEDGER_REQUESTS:
        raise SystemExit("request cap exceeded after discovery")
    result["browser"] = await browser(
        pick(slugs, a.browser), truths, cats, click_discovery=a.click_discovery
    )
    if len(ledger_since(first_id)) > MAX_LEDGER_REQUESTS:
        raise SystemExit("request cap exceeded after browser phase")
    result["traverse"] = await traverse(pick(slugs, a.traverse), truths)
    rows = ledger_since(first_id)
    result["ledger"] = {
        "crawler_requests_seen_by_filmhub": len(rows),
        "by_host": dict(collections.Counter(r["host"] for r in rows).most_common(12)),
        "by_status": dict(sorted(collections.Counter(r["status"] for r in rows).items())),
        "cap": MAX_LEDGER_REQUESTS,
    }
    result["duration_s"] = round(time.time() - t0, 1)
    Path(a.out).write_text(json.dumps(result, indent=1))
    summary = {k: v for k, v in result.items() if k not in ("traverse",)}
    summary["traverse"] = {k: v for k, v in result["traverse"].items() if k != "rows"}
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    asyncio.run(main())
