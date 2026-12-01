"""Click discovery (Phase 5): window.open() mirrors are found, nothing is submitted or navigated.

Needs Chromium; runs with ``RUN_BROWSER_TESTS=1``.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator

import pytest
from antipiracy_contracts.ids import UrlId
from antipiracy_contracts.models.web import LinkRelation, UrlRef

from crawler2.core.configuration.settings import BrowserSettings, HttpFetchSettings
from crawler2.crawlers.browser import BrowserFetcher
from crawler2.crawlers.model import FetchRequest, FetchResult, Outcome
from crawler2.extraction.extract import extract
from tests.fixtures.web import FixtureSite, Route, serve

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_BROWSER_TESTS") != "1", reason="needs Chromium; set RUN_BROWSER_TESTS=1"
)
HTTP = HttpFetchSettings(
    total_timeout_s=5, media_probe_bytes=64 * 1024, ssrf_allowed_networks=["127.0.0.0/8", "::1/128"]
)
HTML = {"Content-Type": "text/html"}
PAGE = b"""<html><body>
<button type="button" data-open="https://mirror.example/listener">Listener</button>
<button type="button" id="b2">Computed</button>
<button type="button" onclick="location.href='/navigates'">Navigates</button>
<form method="post" action="/submitted"><button type="submit">Post</button></form>
<form method="post" action="/submitted2"><button>Default submit</button></form>
<a href="/plain">plain</a>
<script>
document.querySelector('[data-open]').addEventListener('click', function (e) {
  var u = e.currentTarget.getAttribute('data-open');
  var w = window.open(u, '_blank'); if (!w) window.location.href = u;
});
document.getElementById('b2').addEventListener('click', function () {
  window.open('/computed/' + (1 + 1));
});
</script></body></html>"""


@pytest.fixture(scope="module")
def site() -> Iterator[FixtureSite]:
    routes = {
        "/p": Route(headers=HTML, body=PAGE),
        **{
            p: Route(headers=HTML, body=b"<html>x</html>")
            for p in ("/navigates", "/submitted", "/submitted2", "/plain")
        },
    }
    with serve(routes) as s:
        yield s


def fetch(site: FixtureSite, **overrides: object) -> FetchResult:
    async def go() -> FetchResult:
        base: dict[str, object] = {"navigation_timeout_s": 5, "settle_s": 0.2, "contexts": 1}
        f = BrowserFetcher(BrowserSettings(**{**base, **overrides}), HTTP)  # type: ignore[arg-type]
        await f.start()
        try:
            url = site.url("/p")
            return await f.fetch(FetchRequest(url=url, url_id=UrlId.of(url)))  # type: ignore[arg-type]
        finally:
            await f.close()

    return asyncio.run(go())


def test_click_discovery_finds_window_open_urls_and_never_navigates_or_submits(
    site: FixtureSite,
) -> None:
    result = fetch(site, click_discovery=True)
    assert result.outcome is Outcome.OK
    assert result.body is not None
    assert result.final_url == site.url("/p")  # the page did not navigate
    links = extract(result.body, page=UrlRef.of(site.url("/p")), content_type="text/html").links
    onclick = {link.target.url for link in links if link.relation is LinkRelation.ONCLICK}
    assert "https://mirror.example/listener" in onclick  # listener-based, not in any attribute
    assert site.url("/computed/2") in onclick  # computed in script, observed at click time
    assert site.url("/navigates") in onclick  # also literal in the onclick attribute (static)
    for path in ("/navigates", "/submitted", "/submitted2", "/computed/2"):
        assert site.state.requests_to(path) == [], path  # nothing left the browser
    forms = {
        link.target.url: link.method for link in links if link.relation is LinkRelation.FORM_ACTION
    }
    assert forms == {site.url("/submitted"): "POST", site.url("/submitted2"): "POST"}


def test_default_is_off(site: FixtureSite) -> None:
    result = fetch(site)
    assert result.body is not None
    links = extract(result.body, page=UrlRef.of(site.url("/p")), content_type="text/html").links
    onclick = {link.target.url for link in links if link.relation is LinkRelation.ONCLICK}
    assert "https://mirror.example/listener" not in onclick
