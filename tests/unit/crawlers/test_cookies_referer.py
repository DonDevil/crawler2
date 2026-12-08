"""Opt-in cookie persistence across attempts and the Referer header (mock transport, no network)."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from antipiracy_contracts.models.web import UrlRef

from crawler2.core.configuration.settings import HttpFetchSettings
from crawler2.crawlers.http import HttpFetcher, referer_for
from crawler2.crawlers.model import FetchRequest
from crawler2.crawlers.policy import LinkClass, Provenance
from crawler2.crawlers.tor import TorFetcher

SITE = "http://mirror-one.test"


class Site(httpx.AsyncBaseTransport):
    """/page sets a session cookie; /dl needs it and a same-origin Referer; /flaky 503s twice."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.flaky: dict[str, int] = {}

    @staticmethod
    def _reply(
        req: httpx.Request, status: int, body: bytes, extra: dict[str, str] | None = None
    ) -> httpx.Response:
        headers = {"content-type": "text/html", **(extra or {})}
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body), request=req)

    async def handle_async_request(self, req: httpx.Request) -> httpx.Response:
        self.seen.append(req)
        cookie = req.headers.get("cookie", "")
        sid = cookie.split("sid=")[1].split(";")[0] if "sid=" in cookie else None
        if req.url.path == "/page":
            return self._reply(req, 200, b"<a href='/dl'>dl</a>", {"set-cookie": "sid=abc; Path=/"})
        if req.url.path == "/dl":
            ok = sid == "abc" and req.headers.get("referer", "").startswith(SITE)
            return self._reply(req, 200 if ok else 403, b"file" if ok else b"no")
        if req.url.path == "/flaky":
            visitor = sid or f"v{len(self.flaky)}"  # no cookie = a new visitor
            n = self.flaky[visitor] = self.flaky.get(visitor, 0) + 1
            return self._reply(
                req, 503 if n <= 2 else 200, b"x", {"set-cookie": f"sid={visitor}; Path=/"}
            )
        return self._reply(req, 404, b"")


def fetch(site: Site, settings: HttpFetchSettings, urls: list[str], prov: Provenance | None = None):
    fetcher = HttpFetcher(settings, transport=site)

    async def go() -> list[int | None]:
        try:
            out = []
            for u in urls:
                r = await fetcher.fetch(
                    FetchRequest(url=u, url_id=UrlRef.of(u).url_id, provenance=prov)
                )
                out.append(r.status)
            return out
        finally:
            await fetcher.close()

    return asyncio.run(go())


def prov(origin: str) -> Provenance:
    return Provenance(
        link_id="L", origin_page_url=origin, link_url=SITE + "/dl", link_class=LinkClass.ORDINARY
    )


def test_by_default_nothing_survives_an_attempt_and_no_referer_is_sent() -> None:
    site = Site()
    assert fetch(
        site, HttpFetchSettings(), [SITE + "/page", SITE + "/dl"], prov(SITE + "/page")
    ) == [200, 403]
    assert all("cookie" not in r.headers and "referer" not in r.headers for r in site.seen)


def test_cookie_persistence_alone_is_not_enough_for_a_referer_checking_link() -> None:
    site = Site()
    assert fetch(site, HttpFetchSettings(cookie_persist_s=60), [SITE + "/page", SITE + "/dl"]) == [
        200,
        403,
    ]
    assert site.seen[1].headers["cookie"] == "sid=abc"


def test_cookie_and_referer_together_open_the_session_and_referer_dependent_link() -> None:
    site = Site()
    s = HttpFetchSettings(cookie_persist_s=60, send_referer=True)
    assert fetch(site, s, [SITE + "/page", SITE + "/dl"], prov(SITE + "/page")) == [200, 200]
    assert site.seen[1].headers["referer"] == SITE + "/page"


def test_a_session_counted_failure_recovers_on_retry_only_with_persistence() -> None:
    urls = [SITE + "/flaky"] * 3
    assert fetch(Site(), HttpFetchSettings(), urls) == [
        503,
        503,
        503,
    ]  # every attempt is a new visitor
    assert fetch(Site(), HttpFetchSettings(cookie_persist_s=60), urls) == [
        503,
        503,
        200,
    ]  # same visitor, 3rd attempt


def test_cookies_stay_with_their_host() -> None:
    site = Site()
    s = HttpFetchSettings(cookie_persist_s=60)
    fetch(site, s, [SITE + "/page", "http://other.test/page"])
    assert (
        "cookie" not in site.seen[1].headers
    )  # the jar never sends mirror-one's cookie to other.test


def test_tor_fetcher_never_persists_cookies() -> None:
    assert HttpFetcher._may_persist_cookies is True
    assert TorFetcher._may_persist_cookies is False


@pytest.mark.parametrize(
    ("origin", "target", "expected"),
    [
        (
            "https://a.test/p?x=1#f",
            "https://a.test/q",
            "https://a.test/p?x=1",
        ),  # same origin: full, no fragment
        ("https://a.test/p", "https://b.test/q", "https://a.test/"),  # cross origin: origin only
        ("https://a.test/p", "http://a.test/q", None),  # downgrade: nothing
        ("http://a.test/p", "https://b.test/q", "http://a.test/"),
        ("ftp://a.test/p", "http://a.test/q", None),
        (
            "http://u:pw@a.test:8080/p",
            "http://u:pw@a.test:8080/q",
            "http://a.test:8080/p",
        ),  # no credentials
    ],
)
def test_referer_follows_the_browser_default_policy(
    origin: str, target: str, expected: str | None
) -> None:
    assert referer_for(origin, target) == expected
