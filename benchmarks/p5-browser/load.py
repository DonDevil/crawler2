# ruff: noqa: E501, BLE001, S607
"""Bounded browser-pool load, crash and shutdown qualification (Current Phase 5, 6.3). Local fixture site only.

Phases (one process, real Chromium, egress guard on, click discovery on):
  load      DURATION s of CONCURRENCY parallel fetches over CONTEXTS contexts, small recycle thresholds so
            context and browser recycling happen; samples RSS (driver + Chromium tree) and CPU every 2 s
  crash     SIGKILL the Chromium main process mid-load; measures failed fetches and time to the next success
  shutdown  close() while fetches are in flight; measures time and leftover Chromium/driver processes

    python -I benchmarks/p5-browser/load.py OUT.json [--duration 60] [--concurrency 8] [--contexts 4]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import signal
import statistics
import subprocess
import sys
import time
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from antipiracy_contracts.ids import UrlId  # noqa: E402

from crawler2.core.configuration.settings import BrowserSettings, HttpFetchSettings  # noqa: E402
from crawler2.crawlers.browser import BrowserFetcher  # noqa: E402
from crawler2.crawlers.model import FetchRequest, Outcome  # noqa: E402
from tests.fixtures.web import Route, serve  # noqa: E402

HTML = {"Content-Type": "text/html"}
BODY = (
    "<html><head><title>p{n}</title></head><body>"
    + "".join(f"<p>paragraph {i} lorem ipsum dolor sit amet</p>" for i in range(200))
    + "".join(f'<a href="/page/{i}">l{i}</a>' for i in range(40))
    + '<button type="button" id="b">open</button>'
    + "<script>document.getElementById('b').addEventListener('click',()=>window.open('/m/{n}'));"
    + "var d=[];for(var i=0;i<2000;i++)d.push({i:i,s:'x'.repeat(50)});window.__d=d;</script>"
    + "</body></html>"
)


def git_rev() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            cwd=ROOT,
            check=False,
        ).stdout.strip()
    except OSError:
        return os.environ.get("GIT_REVISION", "")  # inside the image: see the image label


def cgroup() -> dict[str, object]:
    out: dict[str, object] = {}
    for name in ("memory.peak", "memory.max", "memory.current", "memory.events"):
        try:
            out[name] = Path("/sys/fs/cgroup", name).read_text().split()
        except OSError:
            pass
    try:
        st = os.statvfs("/tmp")
        out["tmp_used_mb"] = round((st.f_blocks - st.f_bfree) * st.f_frsize / 2**20, 1)
    except OSError:
        pass
    return out


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(len(xs) * p))], 3) if xs else 0.0


def tree() -> list[psutil.Process]:
    return psutil.Process().children(recursive=True)


def chrome_procs() -> list[psutil.Process]:
    out = []
    for p in tree():
        try:
            if "chrom" in p.name().lower() or "node" in p.name().lower():
                out.append(p)
        except psutil.Error:
            pass
    return out


async def main() -> None:
    import traceback

    try:
        await _main()
    except BaseException:
        traceback.print_exc()
        sys.stderr.flush()
        os._exit(1)


async def _main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--duration", type=float, default=60)
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--contexts", type=int, default=4)
    ap.add_argument("--rss-limit-mb", type=int, default=1200)
    a = ap.parse_args()
    import faulthandler

    faulthandler.dump_traceback_later(a.duration + 12, exit=False)
    routes = {
        f"/page/{n}": Route(headers=HTML, body=BODY.replace("{n}", str(n)).encode())
        for n in range(50)
    }
    http = HttpFetchSettings(ssrf_allowed_networks=["127.0.0.0/8", "::1/128"])
    with serve(routes) as site:
        settings = BrowserSettings(
            navigation_timeout_s=10,
            settle_s=0.2,
            contexts=a.contexts,
            pages_per_context=2,
            recycle_pages=25,
            browser_recycle_pages=400,
            click_discovery=True,
            browser_rss_limit_mb=a.rss_limit_mb,
            blocked_resource_types=[],
        )
        fetcher = BrowserFetcher(settings, http)
        await fetcher.start()
        lat: list[float] = []
        outcomes: dict[str, int] = {}
        events: list[tuple[float, bool]] = []  # (t, ok)
        stop = asyncio.Event()
        t0 = time.monotonic()

        async def worker(w: int) -> None:
            n = w
            while not stop.is_set():
                url = site.url(f"/page/{n % 50}")
                n += a.concurrency
                s = time.monotonic()
                try:
                    r = await fetcher.fetch(FetchRequest(url=url, url_id=UrlId.of(url)))  # type: ignore[arg-type]
                    ok = r.outcome is Outcome.OK
                    outcomes[r.outcome.value] = outcomes.get(r.outcome.value, 0) + 1
                except Exception as exc:  # noqa: BLE001
                    ok = False
                    outcomes[type(exc).__name__] = outcomes.get(type(exc).__name__, 0) + 1
                lat.append(time.monotonic() - s)
                events.append((time.monotonic() - t0, ok))

        samples: list[dict[str, float]] = []

        async def sampler() -> None:
            procs: dict[int, psutil.Process] = {}
            while not stop.is_set():
                rss, cpu = 0.0, 0.0
                for p in tree():
                    procs.setdefault(p.pid, p)
                for pid, p in list(procs.items()):
                    try:
                        rss += p.memory_info().rss
                        cpu += p.cpu_percent(None)
                    except psutil.Error:
                        procs.pop(pid, None)
                samples.append(
                    {
                        "t": round(time.monotonic() - t0, 1),
                        "rss_mb": round(rss / 2**20, 1),
                        "cpu_pct": round(cpu, 1),
                        "procs": len(procs),
                    }
                )
                await asyncio.sleep(2)

        tasks = [asyncio.create_task(worker(i)) for i in range(a.concurrency)] + [
            asyncio.create_task(sampler())
        ]
        crash_at = a.duration * 0.6
        crash: dict[str, object] = {}
        last = 0.0
        while time.monotonic() - t0 < a.duration:
            await asyncio.sleep(0.5)
            if time.monotonic() - t0 - last >= 3:
                last = time.monotonic() - t0
                print(
                    f"t={last:.0f}s fetches={len(events)} ok={sum(1 for _, o in events if o)} rss={samples[-1]['rss_mb'] if samples else 0} health={fetcher.health()}",
                    file=sys.stderr,
                    flush=True,
                )
            if not crash and time.monotonic() - t0 >= crash_at:
                pid = fetcher.pool.browser_pid()
                crash["killed_pid"] = pid
                crash["killed_at_s"] = round(time.monotonic() - t0, 1)
                if pid:
                    os.kill(pid, signal.SIGKILL)
        # shutdown with fetches still in flight
        before = len(chrome_procs())
        s = time.monotonic()
        stop.set()
        try:
            await asyncio.wait_for(fetcher.close(), 60)
        except TimeoutError:
            print("close() timed out after 60 s", file=sys.stderr, flush=True)
        shutdown_s = time.monotonic() - s
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 60)
        await asyncio.sleep(1.0)
        leftover = len(chrome_procs())
        k = crash.get("killed_at_s")
        if isinstance(k, float):
            after = [t for t, ok in events if t > k and ok]
            failed = [t for t, ok in events if t >= k and not ok and t < k + 30]
            crash["failed_fetches_after_kill"] = len(failed)
            crash["first_success_after_kill_s"] = round(after[0] - k, 2) if after else None
            crash["last_failure_after_kill_s"] = round(failed[-1] - k, 2) if failed else None
        st = fetcher.pool.stats
        ok = sum(1 for _, o in events if o)
        rss = [x["rss_mb"] for x in samples]
        half = len(rss) // 2
        result = {
            "tool": "benchmarks/p5-browser/load.py",
            "machine": platform.node(),
            "cpu_count": os.cpu_count(),
            "git": git_rev(),
            "config": {
                "duration_s": a.duration,
                "concurrency": a.concurrency,
                "contexts": a.contexts,
                "pages_per_context": 2,
                "recycle_pages": 25,
                "click_discovery": True,
                "browser_rss_limit_mb": a.rss_limit_mb,
                "egress_guard": settings.egress_guard_enabled,
            },
            "fetches": len(events),
            "ok": ok,
            "outcomes": outcomes,
            "throughput_per_s": round(len(events) / a.duration, 2),
            "latency_s": {
                "p50": pct(lat, 0.5),
                "p95": pct(lat, 0.95),
                "max": round(max(lat), 3),
                "mean": round(statistics.mean(lat), 3),
            },
            "rss_mb": {
                "min": min(rss),
                "max": max(rss),
                "first_half_max": max(rss[:half] or [0]),
                "second_half_max": max(rss[half:] or [0]),
            },
            "cpu_pct_tree": {
                "mean": round(statistics.mean(x["cpu_pct"] for x in samples), 1),
                "max": max(x["cpu_pct"] for x in samples),
            },
            "pool": {
                "browser_launches": st.browser_launches,
                "browser_restarts": st.browser_restarts,
                "browser_recycles": st.browser_recycles,
                "contexts_created": st.contexts_created,
                "contexts_closed": st.contexts_closed,
                "pages_opened": st.pages_opened,
                "pages_closed": st.pages_closed,
            },
            "crash": crash,
            "shutdown": {
                "close_s": round(shutdown_s, 2),
                "chromium_or_driver_procs_before": before,
                "left_after": leftover,
            },
            "cgroup": cgroup(),
            "samples": samples,
        }
        Path(a.out).write_text(json.dumps(result, indent=1) + "\n")
        print("RESULT_JSON:" + json.dumps(result), flush=True)
        print(json.dumps({k: v for k, v in result.items() if k != "samples"}, indent=1))


def run() -> None:
    import traceback

    try:
        asyncio.run(main())
    except BaseException:
        traceback.print_exc()
        sys.stderr.flush()
        os._exit(1)  # tasks stuck on a dead driver must not keep the process alive


if __name__ == "__main__":
    run()
