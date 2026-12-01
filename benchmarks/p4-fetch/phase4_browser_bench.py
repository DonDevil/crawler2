#!/usr/bin/env python3
"""Phase 4 bounded browser benchmark: non-strict vs strict latency, throughput, Chromium RSS.

Workload (identical for both modes, local fixture server on 127.0.0.1, no network):
redirect -> page with css, js and png. Sequential samples (first ``--warmup`` discarded) and a
short concurrent run. Strict = ``external_strict`` policy; non-strict = no policy. Redirect hops
are SSRF-checked in both. Single run on one host: indicative only.

    python benchmarks/p4-fetch/phase4_browser_bench.py --samples 40 --out FILE.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import statistics as st
import sys
import time
from pathlib import Path
from typing import Any

import psutil
from antipiracy_contracts.models.web import UrlRef

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from crawler2.core.configuration.settings import BrowserSettings, HttpFetchSettings, StrictMode
from crawler2.crawlers.browser import BrowserFetcher
from crawler2.crawlers.model import FetchRequest
from crawler2.crawlers.policy import NavigationPolicy
from tests.fixtures.web import Dynamic, FixtureHandler, Route, serve

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)
HTTP = HttpFetchSettings(ssrf_allowed_networks=["127.0.0.0/8"])


def _redirect(h: FixtureHandler) -> None:
    h.send_response(302)
    h.send_header("Location", "/page")
    h.send_header("Content-Length", "0")
    h.end_headers()


ROUTES = {
    "/go": Dynamic(_redirect),
    "/page": Route(
        headers={"Content-Type": "text/html"},
        body=b'<html><link rel=stylesheet href="/a.css"><script src="/a.js"></script>'
        b'<img src="/a.png">bench</html>',
    ),
    "/a.css": Route(headers={"Content-Type": "text/css"}, body=b"body{margin:0}"),
    "/a.js": Route(headers={"Content-Type": "application/javascript"}, body=b"window.x=1;"),
    "/a.png": Route(headers={"Content-Type": "image/png"}, body=PNG),
}


def stats(ms: list[float]) -> dict[str, float]:
    v = sorted(ms)
    return {
        "n": len(v),
        "median_ms": round(st.median(v), 1),
        "p95_ms": round(v[max(0, int(len(v) * 0.95) - 1)], 1),
        "min_ms": round(v[0], 1),
        "max_ms": round(v[-1], 1),
    }


def rss_mb() -> float:
    me = psutil.Process()
    return round(sum(c.memory_info().rss for c in me.children(recursive=True)) / 1e6, 1)


async def run_mode(
    url: str, strict: bool, samples: int, warmup: int, conc: int, ctxs: int, guard: bool | None
) -> dict:
    policy = (
        NavigationPolicy.build(StrictMode.EXTERNAL_STRICT, ["127.0.0.1"], 3) if strict else None
    )
    f = BrowserFetcher(
        BrowserSettings(
            navigation_timeout_s=10,
            settle_s=0.2,
            contexts=ctxs,
            blocked_resource_types=[],
            egress_guard=guard,
        ),
        HTTP,
        policy=policy,
    )
    await f.start()
    try:
        lat: list[float] = []
        reqs: list[int] = []
        for i in range(samples + warmup):
            t = time.perf_counter()
            r = await f.fetch(FetchRequest(url, UrlRef.of(url).url_id))
            dt = (time.perf_counter() - t) * 1000
            assert r.outcome.value == "ok", r.outcome
            if i >= warmup:
                lat.append(dt)
                reqs.append(r.render.requests if r.render else 0)
        rss = rss_mb()
        n = conc * 8
        t = time.perf_counter()
        conc_ms: list[float] = []

        async def timed() -> Any:
            t0 = time.perf_counter()
            out = await f.fetch(FetchRequest(url, UrlRef.of(url).url_id))
            conc_ms.append((time.perf_counter() - t0) * 1000)
            return out

        res = await asyncio.gather(*(timed() for _ in range(n)))
        wall = time.perf_counter() - t
        ok = sum(1 for r in res if r.outcome.value == "ok")
        return {
            "latency": stats(lat),
            "requests_per_fetch": st.median(reqs),
            "chromium_rss_mb_after_sequential": rss,
            "concurrent": {
                "concurrency": conc,
                "fetches": n,
                "ok": ok,
                "wall_s": round(wall, 2),
                "fetches_per_s": round(n / wall, 2),
                "latency": stats(conc_ms),
            },
        }
    finally:
        await f.close()


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=40)
    ap.add_argument("--warmup", type=int, default=3)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--egress-guard", choices=["auto", "off"], default="auto")
    ap.add_argument("--out")
    a = ap.parse_args()
    with serve(ROUTES) as site:
        url = site.url("/go")
        out = {
            "host": platform.node(),
            "cpu": platform.processor() or "see lscpu",
            "tool": __file__,
            "workload": "302 -> html+css+js+png, local fixture, 127.0.0.1",
            "egress_guard": a.egress_guard,
            "settle_s": 0.2,
            "contexts": a.concurrency,
        }
        for name, strict in (("non_strict", False), ("strict_external", True)):
            out[name] = await run_mode(
                url,
                strict,
                a.samples,
                a.warmup,
                a.concurrency,
                a.concurrency,
                None if a.egress_guard == "auto" else False,
            )
            print(name, json.dumps(out[name]))
    if a.out:
        Path(a.out).write_text(json.dumps(out, indent=1))


asyncio.run(main())
