"""Phase 3C: strict navigation enforced in a real Chromium, before requests are sent.

Local deterministic server only. Hosts are ``*.localhost`` names (Chromium maps them to
loopback; the SSRF exemption is the scoped loopback CIDR). The server records every path it
receives, so "blocked before the request" is asserted as "the server never saw the path".
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from typing import Any

import pytest
from antipiracy_contracts.models.web import UrlRef

from crawler2.core.configuration.settings import BrowserSettings, HttpFetchSettings, StrictMode
from crawler2.crawlers.browser import BrowserFetcher
from crawler2.crawlers.model import FetchRequest, FetchResult, Outcome
from crawler2.crawlers.policy import (
    LinkClass,
    NavigationPolicy,
    Provenance,
    TraversalStatus,
)
from tests.fixtures.web import Dynamic, FixtureHandler, FixtureSite, Route, serve

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_BROWSER_TESTS") != "1", reason="needs Chromium; set RUN_BROWSER_TESTS=1"
)

SETTINGS = BrowserSettings(
    navigation_timeout_s=10, settle_s=0.5, contexts=1, blocked_resource_types=[]
)
HTTP = HttpFetchSettings(ssrf_allowed_networks=["127.0.0.0/8", "::1/128"])
SITE = "site.localhost"


def _port(h: FixtureHandler) -> int:
    addr: Any = h.server.server_address
    return int(addr[1])


def html(body: str):  # type: ignore[no-untyped-def]
    def handle(h: FixtureHandler) -> None:
        data = body.replace("{P}", str(_port(h))).encode()
        h.send_response(200)
        h.send_header("Content-Type", "text/html")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    return Dynamic(handle)


def redirect(to: str):  # type: ignore[no-untyped-def]
    def handle(h: FixtureHandler) -> None:
        target = to.replace("{P}", str(_port(h)))
        h.send_response(302)
        h.send_header("Location", target)
        h.send_header("Content-Length", "0")
        h.end_headers()

    return Dynamic(handle)


def ext(n: int, path: str = "") -> str:
    return f"http://ext{n}.localhost:{{P}}/e{n}{path}"


ROUTES: dict[str, Any] = {
    "/a": html("<html><body>internal page</body></html>"),
    "/to-www": redirect(f"http://www.{SITE}:{{P}}/a"),
    "/to-ext": redirect(ext(1)),
    "/internal-hop": redirect(f"http://www.{SITE}:{{P}}/to-ext"),
    # candidate chain: /go -> e1 -> e2 -> e3 -> e4 -> e5
    "/go": redirect(ext(1)),
    "/e1": redirect(ext(2)),
    "/e2": redirect(ext(3)),
    "/e3": redirect(ext(4)),
    "/e4": redirect(ext(5)),
    "/e5": html("<html>end</html>"),
    "/js": html("<html><script>location.href='http://ext1.localhost:{P}/ext-js'</script></html>"),
    "/js-replace": html(
        "<html><script>location.replace('http://ext1.localhost:{P}/ext-replace')</script></html>"
    ),
    "/js-assign": html(
        "<html><script>location.assign('http://ext1.localhost:{P}/ext-assign')</script></html>"
    ),
    "/js-delayed": html(
        "<html><script>setTimeout(()=>{location.href='http://ext1.localhost:{P}/ext-delayed'},200)</script>wait</html>"
    ),
    "/form-post": html(
        '<html><form id="f" method="post" action="http://ext1.localhost:{P}/ext-form"><input name="a" value="1"></form>'  # noqa: E501
        '<script>document.getElementById("f").submit()</script></html>'
    ),
    "/form-blank": html(
        '<html><form id="f" method="post" target="_blank" action="http://ext1.localhost:{P}/ext-form-blank">'
        '<input name="a" value="1"></form><script>document.getElementById("f").submit()</script></html>'  # noqa: E501
    ),
    "/anchor-click": html(
        '<html><a id="a" href="http://ext1.localhost:{P}/ext-anchor">x</a>'
        '<script>document.getElementById("a").click()</script></html>'
    ),
    "/link-preload": html(
        '<html><link rel="preload" as="script" href="http://ext1.localhost:{P}/ext-preload.js">'
        '<link rel="prefetch" href="http://ext1.localhost:{P}/ext-prefetch">x</html>'
    ),
    "/css-import": html(
        '<html><style>@import url("http://ext1.localhost:{P}/ext-import.css");</style>x</html>'
    ),
    "/object-embed": html(
        '<html><object data="http://ext1.localhost:{P}/ext-object"></object>'
        '<embed src="http://ext1.localhost:{P}/ext-embed">x</html>'
    ),
    "/base-href": html(
        '<html><head><base href="http://ext1.localhost:{P}/"></head><body>'
        '<script src="rel-base.js"></script>x</body></html>'
    ),
    "/meta": html(
        '<html><meta http-equiv="refresh" content="0;url=http://ext1.localhost:{P}/ext-meta"></html>'
    ),
    "/iframe": html(
        '<html><body>x<iframe src="http://ext1.localhost:{P}/ext-frame"></iframe></body></html>'
    ),
    "/script": html(
        '<html><script src="http://trk.localhost:{P}/third.js"></script>'
        f'<script src="http://{SITE}:{{P}}/own.js"></script>ok</html>'
    ),
    "/own.js": Route(headers={"Content-Type": "application/javascript"}, body=b"1;"),
    "/popup-ad": html(
        "<html><script>window.open('http://ads-one.localhost:{P}/ad');</script>main</html>"
    ),
    "/newtab": html(
        '<html><a id="x" target="_blank" href="http://ext1.localhost:{P}/ext-tab">t</a>'
        '<script>document.getElementById("x").click()</script>main</html>'
    ),
    "/dl-popup": html(
        "<html><script>window.open('http://ext1.localhost:{P}/dl-popup-target');</script>m</html>"
    ),
    "/dl-popup-target": html("<html>file page</html>"),
    "/to-private": redirect("http://169.254.169.254/latest"),
    "/sw": html(
        "<html><body id=b>w<script>navigator.serviceWorker.register('/sw.js')"
        ".then(()=>document.title='sw:registered',()=>document.title='sw:blocked')</script></body></html>"
    ),
    "/sw.js": Route(headers={"Content-Type": "application/javascript"}, body=b"self.x=1;"),
    "/ext-page": html(
        '<html><script src="http://trk.localhost:{P}/x.js"></script>'
        '<script src="http://ext1.localhost:{P}/own-ext.js"></script>'
        '<a href="http://ext2.localhost:{P}/e-link">more</a></html>'
    ),
    "/own-ext.js": Route(headers={"Content-Type": "application/javascript"}, body=b"1;"),
}


@pytest.fixture(scope="module")
def site() -> Iterator[FixtureSite]:
    with serve(ROUTES) as running:
        yield running


def at(site: FixtureSite, host: str, path: str) -> str:
    return site.base_url.replace("127.0.0.1", host) + path


def policy(mode: StrictMode, hops: int = 3) -> NavigationPolicy:
    return NavigationPolicy.build(mode, [SITE], hops)


def candidate(link_url: str, link_id: str = "lnk_a", **kw: Any) -> Provenance:
    return Provenance(
        link_id=link_id,
        origin_page_url=f"http://{SITE}/movie",
        link_url=link_url,
        link_class=LinkClass.CANDIDATE_DOWNLOAD,
        origin_domain=SITE,
        **kw,
    )


def fetch(pol: NavigationPolicy, url: str, prov: Provenance | None = None) -> FetchResult:
    fetcher = BrowserFetcher(SETTINGS, HTTP, policy=pol)

    async def run() -> FetchResult:
        await fetcher.start()
        try:
            return await fetcher.fetch(FetchRequest(url, UrlRef.of(url).url_id, provenance=prov))
        finally:
            await fetcher.close()

    return asyncio.run(run())


def seen(site: FixtureSite, path: str) -> int:
    return len(site.state.requests_to(path))


INT = policy(StrictMode.INTERNAL_STRICT)
EXT = policy(StrictMode.EXTERNAL_STRICT)


def test_allowed_internal_navigation_and_internal_redirect(site: FixtureSite) -> None:
    r = fetch(INT, at(site, SITE, "/to-www"))
    assert r.outcome is Outcome.OK
    assert r.navigation is not None
    assert r.navigation.blocked_url is None
    assert r.navigation.surface == "browser"
    assert r.navigation.provenance.external_hops_consumed == 0
    assert b"internal page" in (r.body or b"")


def test_internal_strict_blocks_external_http_redirect_before_sending(site: FixtureSite) -> None:
    before = seen(site, "/e1")
    r = fetch(INT, at(site, SITE, "/to-ext"))
    assert r.outcome is Outcome.POLICY_BLOCKED
    assert seen(site, "/e1") == before
    nav = r.navigation
    assert nav is not None
    assert nav.status is TraversalStatus.POLICY_BLOCKED
    assert nav.blocked_domain == "ext1.localhost"
    assert nav.blocked_source_domain == SITE


@pytest.mark.parametrize(
    ("path", "target"),
    [
        ("/js", "/ext-js"),
        ("/meta", "/ext-meta"),
        ("/iframe", "/ext-frame"),
        ("/js-replace", "/ext-replace"),
        ("/js-assign", "/ext-assign"),
        ("/js-delayed", "/ext-delayed"),
        ("/form-post", "/ext-form"),
        ("/form-blank", "/ext-form-blank"),
        ("/anchor-click", "/ext-anchor"),
    ],
)
def test_js_meta_refresh_and_iframe_navigation_never_reach_the_server(
    site: FixtureSite, path: str, target: str
) -> None:
    r = fetch(INT, at(site, SITE, path))
    assert seen(site, target) == 0
    assert r.navigation is not None
    assert r.navigation.blocked_url is not None
    assert r.navigation.blocked_url.endswith(target)


def test_third_party_subresource_is_blocked_and_own_script_allowed(site: FixtureSite) -> None:
    r = fetch(INT, at(site, SITE, "/script"))
    assert r.outcome is Outcome.OK
    assert seen(site, "/third.js") == 0
    assert seen(site, "/own.js") == 1


def test_ad_popup_first_request_is_blocked_and_main_page_unaffected(site: FixtureSite) -> None:
    for pol in (INT, EXT):
        r = fetch(pol, at(site, SITE, "/popup-ad"))
        assert r.outcome is Outcome.OK
        assert b"main" in (r.body or b"")
        assert seen(site, "/ad") == 0
        nav = r.navigation
        assert nav is not None
        assert nav.blocked_url is not None
        assert nav.blocked_url.endswith("/ad")
        assert nav.stop_reason in (
            "external_not_permitted",
            "external_not_candidate_download",
            "popup_not_candidate_download",
        )


def test_ad_popup_inside_a_candidate_traversal_is_still_blocked(site: FixtureSite) -> None:
    url = at(site, SITE, "/popup-ad")
    r = fetch(EXT, url, candidate(url))
    assert seen(site, "/ad") == 0
    assert r.navigation is not None
    assert r.navigation.stop_reason == "popup_not_candidate_download"
    assert r.navigation.external_hops_consumed == 0


def test_new_tab_navigation_is_blocked(site: FixtureSite) -> None:
    r = fetch(INT, at(site, SITE, "/newtab"))
    assert r.outcome is Outcome.OK
    assert seen(site, "/ext-tab") == 0


def test_candidate_download_popup_is_allowed_and_charged_in_external_strict(
    site: FixtureSite,
) -> None:
    url = at(site, SITE, "/dl-popup")
    r = fetch(EXT, url, candidate(url, "lnk_pop"))
    assert seen(site, "/dl-popup-target") == 1
    assert r.navigation is not None
    assert r.navigation.provenance.link_id == "lnk_pop"
    assert r.navigation.external_hops_consumed == 1
    # the same page as an ORDINARY link must not be able to open it
    before = seen(site, "/dl-popup-target")
    fetch(EXT, url, None)
    assert seen(site, "/dl-popup-target") == before


def test_external_strict_candidate_chain_stops_before_the_fourth_external_request(
    site: FixtureSite,
) -> None:
    url = at(site, SITE, "/go")
    r = fetch(EXT, url, candidate(url, "lnk_chain"))
    assert r.outcome is Outcome.REDIRECT_BUDGET_EXHAUSTED
    assert seen(site, "/e3") >= 1
    assert seen(site, "/e4") == 0
    nav = r.navigation
    assert nav is not None
    assert (nav.external_hops_consumed, nav.max_external_hops) == (3, 3)
    assert nav.status is TraversalStatus.BUDGET_EXHAUSTED
    assert nav.blocked_url is not None
    assert nav.blocked_url.endswith("/e4")
    assert nav.provenance.link_id == "lnk_chain"
    assert not any(s.url.endswith("/e4") and s.status for s in nav.steps)


def test_internal_hops_do_not_consume_and_budgets_are_per_link(site: FixtureSite) -> None:
    url = at(site, SITE, "/internal-hop")
    one = fetch(policy(StrictMode.EXTERNAL_STRICT, 1), url, candidate(url, "lnk_1"))
    two = fetch(policy(StrictMode.EXTERNAL_STRICT, 1), url, candidate(url, "lnk_2"))
    for r, lid in ((one, "lnk_1"), (two, "lnk_2")):
        assert r.navigation is not None
        assert r.navigation.provenance.link_id == lid
        assert r.navigation.external_hops_consumed == 1  # not 2: the budgets are independent
        assert r.navigation.blocked_verdict is not None  # e1 -> e2 hop exceeds the ceiling of 1


def test_ordinary_external_link_is_blocked_in_external_strict(site: FixtureSite) -> None:
    before = seen(site, "/e1")
    r = fetch(EXT, at(site, SITE, "/to-ext"), None)
    assert r.outcome is Outcome.POLICY_BLOCKED
    assert seen(site, "/e1") == before


def test_ssrf_still_rejects_private_destinations_in_a_candidate_chain(site: FixtureSite) -> None:
    url = at(site, SITE, "/to-private")
    r = fetch(EXT, url, candidate(url))
    assert r.outcome is Outcome.UNSAFE_DESTINATION


def test_service_workers_are_blocked_in_strict_contexts(site: FixtureSite) -> None:
    r = fetch(INT, at(site, SITE, "/sw"))
    assert r.outcome is Outcome.OK
    assert seen(site, "/sw.js") == 0  # registration was refused before any fetch of the worker


def test_external_destination_page_cannot_expand_beyond_its_own_host(site: FixtureSite) -> None:
    url = at(site, "ext1.localhost", "/ext-page")
    # simulate arriving at an external destination as the candidate chain's first hop
    r = fetch(EXT, at(site, SITE, "/go"), candidate(at(site, SITE, "/go"), "lnk_x"))
    assert r.navigation is not None
    r2 = fetch(policy(StrictMode.EXTERNAL_STRICT, 3), url, candidate(url, "lnk_y"))
    assert seen(site, "/x.js") == 0  # third-party script on the external page: blocked
    assert seen(site, "/own-ext.js") == 1  # its own host's resources: allowed
    assert seen(site, "/e-link") == 0  # links on the page are never followed
    assert r2.navigation is not None
    assert r2.navigation.external_hops_consumed == 1


@pytest.mark.parametrize(
    ("path", "targets"),
    [
        ("/link-preload", ["/ext-preload.js", "/ext-prefetch"]),
        ("/css-import", ["/ext-import.css"]),
        ("/object-embed", ["/ext-object", "/ext-embed"]),
        ("/base-href", ["/rel-base.js"]),
    ],
)
def test_markup_and_css_loaded_externals_never_reach_the_server(
    site: FixtureSite, path: str, targets: list[str]
) -> None:
    """Preload/prefetch, CSS @import, object/embed and a hostile <base> must not reach an external host."""  # noqa: E501
    fetch(INT, at(site, SITE, path))
    for target in targets:
        assert seen(site, target) == 0, (path, target)
