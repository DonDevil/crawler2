"""FilmHub click-discovery evaluation: the same pages through the real browser in off | auto | on.

Ground truth = FilmHub's admin API (per-movie expected mirror links and the host categories). Reported per mode:
unique link targets, mirror recall by link style (truth), extra unique targets versus `off`, interactions
(clicked / skipped / outcomes / timeouts / errors), interaction time, destinations by TRUE host category (an
interaction is a *false positive* when it only reached ad/tracker hosts, *wasted* when it had no effect), duplicate
discoveries, wall time. Bounded: N pages (default 20), crawler-side requests capped by FilmHub's own ledger.

    python -I benchmarks/p5-filmhub/click_modes.py OUT.json [--pages N]
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import campaign as c  # noqa: E402
from antipiracy_contracts.models.web import UrlRef  # noqa: E402

from crawler2.core.configuration.settings import BrowserSettings, HttpFetchSettings  # noqa: E402
from crawler2.crawlers.browser import BrowserFetcher  # noqa: E402
from crawler2.crawlers.model import FetchRequest  # noqa: E402
from crawler2.extraction.extract import extract  # noqa: E402


async def run_mode(mode: str, slugs: list[str], truths: dict, cats: dict[str, str]) -> dict:
    http_s = HttpFetchSettings(user_agent=c.UA, ssrf_allowed_networks=[f"{c.IP}/32"])
    b = BrowserFetcher(
        BrowserSettings(
            navigation_timeout_s=20, settle_s=1.0, contexts=2, blocked_resource_types=[],
            click_discovery=mode,
        ),
        http_s,
    )  # fmt: skip
    await b.start()
    rows, targets_by_page, inter = [], {}, []
    t0 = time.time()
    try:
        for slug in slugs:
            url = f"http://{c.SITE}/movie/{slug}"
            p0 = time.time()
            r = await b.fetch(FetchRequest(url, UrlRef.of(url).url_id))
            dur = time.time() - p0
            if not (r.body and r.status == 200):
                continue
            ex = extract(r.body, page=UrlRef.of(url), content_type="text/html")
            targets_by_page[slug] = {ln.target.url for ln in ex.links}
            row = c.analyse_page(r.body, slug, truths[slug], cats)
            row["page_s"] = dur
            rows.append(row)
            inter += list(r.interactions)
    finally:
        await b.close()
    wall = time.time() - t0
    merged = c.merge(rows)
    clicked = [i for i in inter if i.clicked]
    outcomes = collections.Counter(i.outcome for i in clicked)
    skips = collections.Counter(i.skip_reason for i in inter if not i.clicked)
    dest_cat: collections.Counter[str] = collections.Counter()
    fp = wasted = useful = 0
    all_dest: list[str] = []
    for i in clicked:
        cs = {cats.get(urlsplit(d).hostname or "", "other") for d in i.destinations}
        for d in i.destinations:
            dest_cat[cats.get(urlsplit(d).hostname or "", "other")] += 1
            all_dest.append(d)
        if not i.destinations and not i.new_links:
            wasted += 1
        elif cs and cs <= {"ad", "tracker"}:
            fp += 1
        else:
            useful += 1
    allt = set().union(*targets_by_page.values()) if targets_by_page else set()
    return {
        "mode": mode, "pages": len(rows), "wall_s": round(wall, 1),
        "avg_page_s": round(sum(r["page_s"] for r in rows) / max(1, len(rows)), 2),
        "unique_link_targets": len(allt),
        "total_links_extracted": sum(r["links"] for r in rows),
        "mirror_recall_by_style": merged["mirror_link_discovery_by_style"],
        "ad_tracker_shortener_predicted_as_candidate_or_review":
            merged["ad_tracker_shortener_predicted_as_candidate_or_review"],
        "interactions_total": len(inter), "clicked": len(clicked), "skipped": sum(skips.values()),
        "skip_reasons": dict(skips), "click_outcomes": dict(outcomes),
        "click_failures_timeouts": outcomes.get("timeout", 0) + outcomes.get("error", 0),
        "avg_interaction_s": round(sum(i.elapsed_s for i in clicked) / max(1, len(clicked)), 3),
        "clicks_useful": useful, "clicks_false_positive_only_ad_tracker": fp, "clicks_wasted_no_effect": wasted,
        "click_destinations_by_true_category": dict(dest_cat),
        "click_destinations_total": len(all_dest), "click_destinations_duplicate": len(all_dest) - len(set(all_dest)),
        "_targets": {k: sorted(v) for k, v in targets_by_page.items()},
    }  # fmt: skip


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--pages", type=int, default=20)
    a = ap.parse_args()
    root = c.admin("/api/ground-truth")
    slugs = c.pick([m["slug"] for m in root["movies"]], a.pages)
    cats = c.host_categories(root["hosts"])
    truths = {s: c.admin(f"/api/ground-truth/movies/{s}") for s in slugs}
    first = c.ledger_max_id()
    res: dict = {"truth": {"seed": root["seed"], "config_hash": root["config_hash"]}, "pages_sampled": len(slugs)}
    for mode in ("off", "auto", "on"):
        res[mode] = await run_mode(mode, slugs, truths, cats)
        n = len(c.ledger_since(first))
        res[mode]["ledger_requests_cumulative"] = n
        if n > c.MAX_LEDGER_REQUESTS:
            raise SystemExit("request cap exceeded")
    base = res["off"]["_targets"]
    for mode in ("auto", "on"):
        extra = {s: sorted(set(t) - set(base.get(s, []))) for s, t in res[mode]["_targets"].items()}
        flat = [u for v in extra.values() for u in v]
        res[mode]["extra_unique_targets_vs_off"] = len(set(flat))
        res[mode]["extra_targets_by_true_category"] = dict(
            collections.Counter(cats.get(urlsplit(u).hostname or "", "other") for u in set(flat))
        )
    for mode in ("off", "auto", "on"):
        res[mode].pop("_targets")
    Path(a.out).write_text(json.dumps(res, indent=1))
    print(json.dumps(res, indent=1))


if __name__ == "__main__":
    asyncio.run(main())
