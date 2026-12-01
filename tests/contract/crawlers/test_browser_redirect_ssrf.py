"""Non-strict browser: every redirect hop is SSRF-checked before it is requested.

Two local servers: ``good`` on 127.0.0.1 (the only exempted network) and ``evil`` on
127.0.0.2 (loopback, hence a disallowed destination). A rejected hop is proven by the evil
server's request log staying empty.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from typing import Any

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
    navigation_timeout_s=10, settle_s=0.5, contexts=1, blocked_resource_types=[]
)
HTTP = HttpFetchSettings(ssrf_allowed_networks=["127.0.0.1/32"])
HTML = {"Content-Type": "text/html"}


def redirect(to: str, status: int = 302) -> Dynamic:
    def handle(h: FixtureHandler) -> None:
        h.send_response(status)
        h.send_header("Location", to)
        h.send_header("Content-Length", "0")
        h.end_headers()

    return Dynamic(handle)


@pytest.fixture(scope="module")
def evil() -> Iterator[FixtureSite]:
    routes: dict[str, Any] = {
        "/secret": Route(headers=HTML, body=b"<html>EVIL-SECRET</html>"),
        "/img.png": Route(headers={"Content-Type": "image/png"}, body=b"x"),
        "/file.bin": Route(headers={"Content-Type": "application/octet-stream"}, body=b"x"),
    }
    with serve(routes, host="127.0.0.2") as site:
        yield site


@pytest.fixture(scope="module")
def good(evil: FixtureSite) -> Iterator[FixtureSite]:
    e = evil.base_url
    routes: dict[str, Any] = {
        "/ok": Route(headers=HTML, body=b"<html>GOOD-OK</html>"),
        "/to-ok": redirect("/ok"),
        "/to-ok-301": redirect("/ok", 301),
        "/to-evil": redirect(f"{e}/secret"),
        "/hop2": redirect("/hop3"),
        "/hop3": redirect(f"{e}/secret"),
        "/multi": redirect("/hop2"),
        "/loop": redirect("/loop2"),
        "/loop2": redirect("/loop"),
        "/js-evil": Route(
            headers=HTML, body=f"<html><script>location.href='{e}/secret'</script></html>".encode()
        ),
        "/sub-redir": Route(
            headers=HTML, body=b'<html><body><img src="/img-redir">main</body></html>'
        ),
        "/img-redir": redirect(f"{e}/img.png"),
        "/dl-redir": redirect(f"{e}/file.bin"),
        "/popup": Route(
            headers=HTML,
            body=b"<html><script>window.open('/to-evil')</script></html>",
        ),
        "/chain-ok": redirect("/chain-ok2"),
        "/chain-ok2": redirect("/ok"),
        "/long-0": redirect("/long-1"),
        **{f"/long-{i}": redirect(f"/long-{i + 1}") for i in range(1, 30)},
        "/sub-chain": Route(
            headers=HTML,
            body=b"<html><script>fetch('/chain-ok').then(r=>r.text()).then(t=>"
            b"document.title=t.length)</script>x</html>",
        ),
        "/post-303": redirect("/echo", 303),
        "/post-307": redirect("/echo", 307),
        "/echo": Route(headers=HTML, body=b"<html>ECHO</html>"),
        "/ref-page": Route(
            headers=HTML,
            body=b"<html><script>fetch('/ref-hop1')</script>r</html>",
        ),
        "/ref-hop1": redirect("/ref-hop2"),
        "/ref-hop2": Route(headers=HTML, body=b"<html>REF</html>"),
        "/post-page": Route(
            headers=HTML,
            body=b"<html><script>fetch('/post-303',{method:'POST',body:'payload'});"
            b"fetch('/post-307',{method:'POST',body:'payload'});</script>p</html>",
        ),
        "/fetch-redir": Route(
            headers=HTML,
            body=b"<html><script>fetch('/to-evil').catch(()=>{})</script>fetcher</html>",
        ),
    }
    with serve(routes) as site:
        yield site


def _fetch(url: str) -> FetchResult:
    fetcher = BrowserFetcher(SETTINGS, HTTP)

    async def run() -> FetchResult:
        await fetcher.start()
        try:
            return await fetcher.fetch(FetchRequest(url, UrlRef.of(url).url_id))
        finally:
            await fetcher.close()

    return asyncio.run(run())


def _evil_hits(evil: FixtureSite) -> list[str]:
    return [r.path for r in evil.state.requests]


@pytest.fixture(autouse=True)
def _reset(evil: FixtureSite) -> None:
    with evil.state.lock:
        evil.state.requests.clear()


def test_allowed_redirect_is_followed(good: FixtureSite) -> None:
    result = _fetch(good.url("/to-ok"))
    assert result.body is not None
    assert b"GOOD-OK" in result.body


@pytest.mark.parametrize(
    "path", ["/to-evil", "/multi", "/js-evil", "/popup", "/fetch-redir", "/sub-redir", "/dl-redir"]
)
def test_disallowed_destination_is_never_requested(
    path: str, good: FixtureSite, evil: FixtureSite
) -> None:
    result = _fetch(good.url(path))
    assert _evil_hits(evil) == [], (path, _evil_hits(evil), result.outcome)
    assert not (result.body and b"EVIL-SECRET" in result.body)
    if path in ("/to-evil", "/multi"):  # main-frame hop refused: the fetch itself fails closed
        assert result.outcome is Outcome.UNSAFE_DESTINATION


def test_redirect_loop_terminates(good: FixtureSite, evil: FixtureSite) -> None:
    result = _fetch(good.url("/loop"))
    assert _evil_hits(evil) == []
    assert result.outcome is Outcome.REDIRECT_ERROR


def test_allowed_multi_hop_chain_is_followed(good: FixtureSite) -> None:
    result = _fetch(good.url("/chain-ok"))
    assert result.body is not None
    assert b"GOOD-OK" in result.body
    assert result.final_url is not None
    assert result.final_url.endswith("/ok")
    assert [h.location.rsplit("/", 1)[-1] for h in result.redirects] == ["chain-ok2", "ok"]


def test_redirect_budget_is_enforced_without_reaching_the_end(good: FixtureSite) -> None:
    result = _fetch(good.url("/long-0"))
    assert result.outcome is Outcome.REDIRECT_ERROR
    assert good.state.requests_to("/long-29") == []


def test_post_redirect_semantics_are_preserved(good: FixtureSite) -> None:
    with good.state.lock:
        good.state.requests.clear()
    _fetch(good.url("/post-page"))
    seen = {(r.path, r.method, r.body) for r in good.state.requests}
    assert ("/post-303", "POST", b"payload") in seen
    assert ("/post-307", "POST", b"payload") in seen
    echoes = sorted((r.method, r.body) for r in good.state.requests_to("/echo"))
    assert echoes == [("GET", b""), ("POST", b"payload")]  # 303 -> GET, 307 keeps POST + body


def test_referer_is_kept_through_an_allowed_redirect_chain(good: FixtureSite) -> None:
    with good.state.lock:
        good.state.requests.clear()
    _fetch(good.url("/ref-page"))
    hop1 = good.state.requests_to("/ref-hop1")
    hop2 = good.state.requests_to("/ref-hop2")
    assert hop1
    assert hop2
    assert str(hop1[0].headers.get("referer")).endswith("/ref-page")
    assert str(hop2[0].headers.get("referer")).endswith("/ref-page")  # re-issued hop keeps it


def test_rejected_redirect_leaves_session_cookie_state_unharmed(
    good: FixtureSite, evil: FixtureSite
) -> None:
    """A refused hop sends nothing to the evil host (no cookies/headers leak to it)."""
    _fetch(good.url("/to-evil"))
    assert _evil_hits(evil) == []


def test_timeout_during_a_redirect_never_reaches_a_rejected_destination(
    evil: FixtureSite,
) -> None:
    """A hop that stalls past the navigation timeout fails closed; its (rejected) target is
    never requested, even after the stalled hop eventually answers."""
    import time

    def slow_redirect(h: FixtureHandler) -> None:
        time.sleep(4)  # > navigation_timeout_s below
        try:
            h.send_response(302)
            h.send_header("Location", f"{evil.url('/secret')}")
            h.send_header("Content-Length", "0")
            h.end_headers()
        except OSError:  # the browser already gave up on this connection
            pass

    with serve({"/slow": Dynamic(slow_redirect)}) as slow:
        fetcher = BrowserFetcher(
            BrowserSettings(
                navigation_timeout_s=2, settle_s=0.2, contexts=1, blocked_resource_types=[]
            ),
            HTTP,
        )

        async def run() -> FetchResult:
            await fetcher.start()
            try:
                url = slow.url("/slow")
                return await fetcher.fetch(FetchRequest(url, UrlRef.of(url).url_id))
            finally:
                await fetcher.close()

        result = asyncio.run(run())
        time.sleep(1)  # let the stalled hop answer after the timeout
    assert result.outcome is Outcome.TIMEOUT
    assert _evil_hits(evil) == []
