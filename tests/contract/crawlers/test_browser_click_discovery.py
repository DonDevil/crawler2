# ruff: noqa: PT018
"""Click discovery (Phase 5): window.open() mirrors are found, nothing is submitted or navigated.

Needs Chromium; runs with ``RUN_BROWSER_TESTS=1``.
"""

from __future__ import annotations

import asyncio
import os
import re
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
    result = fetch(site, click_discovery="on")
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


def test_off_mode_never_interacts(site: FixtureSite) -> None:
    result = fetch(site, click_discovery="off")
    assert result.interactions == ()
    assert result.body is not None
    links = extract(result.body, page=UrlRef.of(site.url("/p")), content_type="text/html").links
    onclick = {link.target.url for link in links if link.relation is LinkRelation.ONCLICK}
    assert "https://mirror.example/listener" not in onclick


# --- modes, evidence, limits and safety on a realistic page ---------------------------------------

REAL = b"""<html><body>
<button type="button" id="dl">Download 720p</button>
<button type="button" id="wait">Please wait</button>
<button type="button" id="reveal">Show link</button>
<button type="button" id="mystery">Mystery</button>
<button type="button" id="login">Log in</button>
<button type="button" id="buy">Buy premium</button>
<button type="button" id="postdl">Download file</button>
<button type="button" id="evil">Download mirror 2</button>
<button type="button" id="hidden" style="display:none">Download hidden</button>
<form method="post" action="/submitted"><button type="submit">Download (form)</button></form>
<div id="slot"></div>
<script>
document.getElementById('dl').addEventListener('click', function () {
  window.open('/files/movie-720.mp4');
});
document.getElementById('wait').addEventListener('click', function () {
  setTimeout(function () { window.location.href = '/delayed/target'; }, 600);
});
document.getElementById('reveal').addEventListener('click', function () {
  document.getElementById('slot').innerHTML = '<a href="/revealed/link">mirror</a>';
});
document.getElementById('mystery').addEventListener('click', function () {
  window.open('/files/mystery.bin');
});
document.getElementById('login').addEventListener('click', function () {
  window.open('/account/login');
});
document.getElementById('buy').addEventListener('click', function () {
  window.open('/pay');
});
document.getElementById('postdl').addEventListener('click', function () {
  fetch('/api/post', {method: 'POST', body: 'x'});
});
document.getElementById('evil').addEventListener('click', function () {
  window.open('http://169.254.169.254/latest/meta-data');
});
</script></body></html>"""


@pytest.fixture(scope="module")
def real_site() -> Iterator[FixtureSite]:
    paths = (
        "/files/movie-720.mp4", "/files/mystery.bin", "/delayed/target", "/revealed/link",
        "/account/login", "/pay", "/api/post", "/submitted",
    )  # fmt: skip
    routes = {
        "/p": Route(headers=HTML, body=REAL),
        **{p: Route(headers=HTML, body=b"<html>x</html>") for p in paths},
    }
    with serve(routes) as s:
        yield s


def by_text(result: FetchResult) -> dict[str, object]:
    return {r.text: r for r in result.interactions}


def test_auto_clicks_download_wait_and_reveal_and_records_evidence(real_site: FixtureSite) -> None:
    result = fetch(real_site, click_discovery="auto", click_wait_s=1.2)
    recs = by_text(result)
    dl, wait, reveal = recs["Download 720p"], recs["Please wait"], recs["Show link"]
    assert dl.clicked and dl.kind == "download" and dl.outcome == "destination_found"  # type: ignore[attr-defined]
    assert dl.destinations == (real_site.url("/files/movie-720.mp4"),)  # type: ignore[attr-defined]
    assert dl.selector.startswith("button#dl[")  # type: ignore[attr-defined]
    assert dl.source_page == real_site.url("/p")  # type: ignore[attr-defined]
    assert wait.kind == "wait" and wait.delayed  # type: ignore[attr-defined]
    assert wait.destinations == (real_site.url("/delayed/target"),)  # type: ignore[attr-defined]
    assert reveal.outcome == "destination_found" and reveal.new_links == 1  # type: ignore[attr-defined]
    mystery = recs["Mystery"]
    assert (mystery.clicked, mystery.skip_reason) == (False, "uncertain_purpose")  # type: ignore[attr-defined]


def test_on_mode_also_clicks_uncertain_controls(real_site: FixtureSite) -> None:
    result = fetch(real_site, click_discovery="on")
    mystery = by_text(result)["Mystery"]
    assert mystery.clicked  # type: ignore[attr-defined]
    assert mystery.destinations == (real_site.url("/files/mystery.bin"),)  # type: ignore[attr-defined]


@pytest.mark.parametrize("mode", ["auto", "on"])
def test_unsafe_controls_forms_and_destinations_are_never_touched(
    real_site: FixtureSite, mode: str
) -> None:
    result = fetch(real_site, click_discovery=mode)
    recs = by_text(result)
    for text, reason in (
        ("Log in", "unsafe_purpose:log in"),
        ("Buy premium", "unsafe_purpose:buy"),
        ("Download hidden", "hidden"),
        ("Download (form)", "submit_control"),
    ):
        assert (recs[text].clicked, recs[text].skip_reason) == (False, reason), text  # type: ignore[attr-defined]
    evil = recs["Download mirror 2"]
    assert evil.clicked and evil.destinations == ()  # type: ignore[attr-defined]
    assert evil.rejected == ("http://169.254.169.254/latest/meta-data",)  # type: ignore[attr-defined]
    assert result.final_url == real_site.url("/p")  # the page never navigated
    assert recs["Download file"].clicked  # type: ignore[attr-defined]
    for path in ("/account/login", "/pay", "/submitted", "/api/post"):
        assert real_site.state.requests_to(path) == [], path  # nothing posted, nothing followed
    for path in ("/files/movie-720.mp4", "/delayed/target", "/revealed/link"):
        assert real_site.state.requests_to(path) == [], path  # discovered, not downloaded


def test_discovered_urls_reach_the_extractor_only_when_screened(real_site: FixtureSite) -> None:
    result = fetch(real_site, click_discovery="auto", click_wait_s=1.2)
    assert result.body is not None
    page = UrlRef.of(real_site.url("/p"))
    ex = extract(result.body, page=page, content_type="text/html")
    urls = {link.target.url for link in ex.links}
    urls |= {m.locator.url for m in ex.media}
    assert real_site.url("/files/movie-720.mp4") in urls  # media extension: surfaced as media
    assert real_site.url("/delayed/target") in urls
    assert real_site.url("/revealed/link") in urls
    # the engine itself never exposes a refused destination (the page's own script text is a
    # separate, static source that admission screens as before)
    assert "169.254" not in "".join(re.findall(r'data-c2-opened="[^"]*"', result.body.decode()))


def test_click_limits(real_site: FixtureSite) -> None:
    result = fetch(real_site, click_discovery="auto", click_discovery_max=1)
    clicked = [r for r in result.interactions if r.clicked]
    assert len(clicked) == 1
    capped = [r for r in result.interactions if r.skip_reason == "click_cap_reached"]
    assert capped  # eligible candidates over the cap are recorded, not dropped silently
    result = fetch(real_site, click_discovery="auto", click_discovery_budget_s=0.25)
    assert (
        any(r.skip_reason == "time_budget" for r in result.interactions)
        or len([r for r in result.interactions if r.clicked]) < 3
    )
