"""Real Chromium behind the validating egress proxy (Phase 5, R-1; security.md §1.1).

Layout: ``good`` serves from 127.0.0.2 and is the only exempt network (``127.0.0.2/32``); the "evil"
listener is on 127.0.0.1 / ::1 and is NOT exempt. The app-side route check is made to *approve* the
name ``localhost`` (injected resolver answers a public address), exactly the check-versus-connect
divergence of a rebinding server; the proxy resolves with the real resolver, sees loopback and must
refuse. A rejected destination is proven by the evil listener accepting zero TCP connections.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import threading
from collections.abc import Iterator
from typing import Any

import psutil
import pytest
from antipiracy_contracts.models.web import UrlRef

from crawler2.core.configuration.settings import BrowserSettings, HttpFetchSettings
from crawler2.crawlers.browser import BrowserFetcher
from crawler2.crawlers.model import FetchRequest, FetchResult, Outcome
from tests.fixtures.web import Dynamic, FixtureHandler, FixtureSite, Route, serve

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_BROWSER_TESTS") != "1", reason="needs Chromium; set RUN_BROWSER_TESTS=1"
)

SETTINGS = BrowserSettings(
    navigation_timeout_s=8, settle_s=0.4, contexts=1, blocked_resource_types=[]
)
HTTP = HttpFetchSettings(ssrf_allowed_networks=["127.0.0.2/32"])
HTML = {"Content-Type": "text/html"}


def _public(_host: str, port: int) -> list[tuple[Any, ...]]:
    """The route-time view of every name: a public address (the check passes)."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


class Evil:
    """TCP listeners on loopback that count accepted connections (HTTP is never served)."""

    def __init__(self) -> None:
        self.connections = 0
        self.port = 0
        self._socks: list[socket.socket] = []
        self._stop = False

    def start(self) -> None:
        s4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s4.bind(("127.0.0.1", 0))
        self.port = s4.getsockname()[1]
        self._socks = [s4]
        try:
            s6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            s6.bind(("::1", self.port))
            self._socks.append(s6)
        except OSError:
            pass  # no IPv6 loopback on this host: only the IPv4 listener is checked
        for s in self._socks:
            s.listen(16)
            s.settimeout(0.2)
            threading.Thread(target=self._accept, args=(s,), daemon=True).start()

    def _accept(self, s: socket.socket) -> None:
        while not self._stop:
            try:
                conn, _ = s.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.connections += 1
            conn.close()

    def stop(self) -> None:
        self._stop = True
        for s in self._socks:
            s.close()

    @property
    def has_ipv6(self) -> bool:
        return len(self._socks) > 1


@pytest.fixture(scope="module")
def evil() -> Iterator[Evil]:
    e = Evil()
    e.start()
    yield e
    e.stop()


def _redirect(to: str, status: int = 302) -> Dynamic:
    def handle(h: FixtureHandler) -> None:
        h.send_response(status)
        h.send_header("Location", to)
        h.send_header("Content-Length", "0")
        h.end_headers()

    return Dynamic(handle)


@pytest.fixture(scope="module")
def good(evil: Evil) -> Iterator[FixtureSite]:
    e = f"http://localhost:{evil.port}"

    def page(body: str) -> Route:
        return Route(headers=HTML, body=body.encode())

    routes: dict[str, Any] = {
        "/ok": page("<html>GOOD-OK</html>"),
        "/redirect": _redirect(f"{e}/secret"),
        "/redirect-chain": _redirect("/redirect"),
        "/subresources": page(
            f'<html><link rel=stylesheet href="{e}/a.css"><script src="{e}/a.js"></script>'
            f'<img src="{e}/a.png"><iframe src="{e}/frame"></iframe>sub</html>'
        ),
        "/js-fetch": page(
            f"<html><script>fetch('{e}/x',{{mode:'no-cors'}}).catch(()=>{{}});"
            f"new XMLHttpRequest().open('GET','{e}/y');"
            f"var x=new XMLHttpRequest();x.open('GET','{e}/y');try{{x.send()}}catch(e){{}}"
            "</script>js</html>"
        ),
        "/popup": page(f"<html><script>window.open('{e}/pop');</script>popup</html>"),
        "/newtab": page(
            f'<html><a id=l target=_blank href="{e}/tab">t</a>'
            "<script>document.getElementById('l').click()</script>tab</html>"
        ),
        "/download": page(
            f'<html><a id=d href="{e}/file.bin" download>d</a>'
            "<script>document.getElementById('d').click()</script>dl</html>"
        ),
        "/websocket": page(
            f"<html><script>try{{new WebSocket('ws://localhost:{evil.port}/ws')}}catch(e){{}}"
            "</script>ws</html>"
        ),
        "/meta-refresh": page(f'<html><meta http-equiv=refresh content="0;url={e}/m">m</html>'),
    }
    with serve(routes, host="127.0.0.2") as site:
        yield site


def _run(fetcher: BrowserFetcher, url: str) -> FetchResult:
    async def go() -> FetchResult:
        return await fetcher.fetch(FetchRequest(url, UrlRef.of(url).url_id))

    return asyncio.run(go())


@contextlib.contextmanager
def _fetcher() -> Iterator[tuple[BrowserFetcher, asyncio.AbstractEventLoop]]:
    """One browser + proxy on one event loop, reused across several fetches."""
    loop = asyncio.new_event_loop()
    f = BrowserFetcher(SETTINGS, HTTP, resolver=_public)
    loop.run_until_complete(f.start())
    try:
        yield f, loop
    finally:
        loop.run_until_complete(f.close())
        loop.close()


def _fetch(f: BrowserFetcher, loop: asyncio.AbstractEventLoop, url: str) -> FetchResult:
    return loop.run_until_complete(f.fetch(FetchRequest(url, UrlRef.of(url).url_id)))


def test_approved_destination_still_works_through_the_proxy(good: FixtureSite) -> None:
    with _fetcher() as (f, loop):
        r = _fetch(f, loop, good.url("/ok"))
        assert r.outcome is Outcome.OK
        assert r.body is not None
        assert b"GOOD-OK" in r.body
        assert f.egress is not None
        assert f.egress.stats["allowed"] >= 1


@pytest.mark.parametrize(
    "path",
    [
        "/redirect",
        "/redirect-chain",
        "/subresources",
        "/js-fetch",
        "/popup",
        "/newtab",
        "/download",
        "/websocket",
        "/meta-refresh",
    ],
)
def test_rejected_destination_receives_zero_connections(
    path: str, good: FixtureSite, evil: Evil
) -> None:
    before = evil.connections
    with _fetcher() as (f, loop):
        _fetch(f, loop, good.url(path))
        assert f.egress is not None
        rejected = sum(v for k, v in f.egress.stats.items() if k.startswith("rejected_"))
    assert evil.connections == before, path
    if (
        path != "/websocket"
    ):  # ws:// is already refused by the app-side scheme check (a stricter layer)
        # the guard is what stopped the extras, not a dead proxy
        assert rejected >= 1, (path, dict(f.egress.stats))


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_loopback_navigation_is_not_a_proxy_bypass(host: str, evil: Evil) -> None:
    before = evil.connections
    url = f"http://{host}:{evil.port}/"
    with _fetcher() as (f, loop):
        r = _fetch(f, loop, url)
    assert r.outcome is not Outcome.OK
    assert evil.connections == before, url


def test_fails_closed_when_the_proxy_dies_and_never_goes_direct(good: FixtureSite) -> None:
    with _fetcher() as (f, loop):
        assert _fetch(f, loop, good.url("/ok")).outcome is Outcome.OK
        seen = len(good.state.requests)
        assert f.egress is not None
        loop.run_until_complete(f.egress.stop())  # the proxy dies mid-run
        r = _fetch(f, loop, good.url("/ok"))
        assert r.outcome is not Outcome.OK
        assert len(good.state.requests) == seen  # nothing reached the server directly


def test_browser_is_launched_with_an_explicit_proxy_and_no_direct_fallback(
    good: FixtureSite,
) -> None:
    with _fetcher() as (f, _loop):
        assert f.egress is not None
        main = [
            " ".join(c.cmdline())
            for c in psutil.Process().children(recursive=True)
            if "--type=" not in " ".join(c.cmdline()) and "chrom" in c.name().lower()
        ]
        assert main, "browser process not found"
        cmd = main[0]
        assert f"--proxy-server=127.0.0.1:{f.egress.port}" in cmd or "--proxy-server=" in cmd
        assert "--no-proxy-server" not in cmd
        assert "--proxy-auto-detect" not in cmd
        assert "--proxy-pac-url" not in cmd
        assert "<-loopback>" in cmd
        assert "--disable-quic" in cmd
        assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in cmd
