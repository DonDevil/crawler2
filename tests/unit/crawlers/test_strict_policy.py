"""Strict navigation policy on the HTTP path (Phase 2): fake transport, no network.

Every test asserts the *exact requests the transport received*: a blocked destination
must never be among them. The SSRF guard is kept in the stack (``GuardedTransport``
around the fake) so the tests also prove SSRF still applies when the policy allows.
"""

from __future__ import annotations

import asyncio
import itertools
import socket
from dataclasses import replace
from typing import Any

import httpx
import pytest
from antipiracy_contracts.models.web import UrlRef

from crawler2.core.configuration.settings import (
    HttpFetchSettings,
    Settings,
    StrictMode,
    StrictSettings,
    TorSettings,
)
from crawler2.core.netguard import GuardedTransport, parse_networks
from crawler2.crawlers.decide import decide
from crawler2.crawlers.http import HttpFetcher
from crawler2.crawlers.model import FetchRequest, FetchResult, Outcome
from crawler2.crawlers.policy import (
    Disposition,
    LinkClass,
    NavigationPolicy,
    Provenance,
    Verdict,
    host_in_domains,
    normalize_host,
)
from crawler2.crawlers.recorder import p1_outcome
from crawler2.crawlers.tor import TorFetcher
from tests.fixtures.mediaweb import public_resolver

SITE = "https://isaidub.com"
INTERNAL = {"isaidub.com"}


class FakeTransport(httpx.AsyncBaseTransport):
    """url -> ``(status, location)`` | ``Exception``; unknown urls answer 200 'ok'."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes = routes or {}
        self.requests: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        route = self.routes.get(url, (200, None))
        if isinstance(route, Exception):
            raise route
        status, location = route
        headers = {"location": location} if location else {}
        headers["content-type"] = "text/html"
        return httpx.Response(
            status, headers=headers, stream=httpx.ByteStream(b"<html>ok</html>"), request=request
        )


def redirects(*urls: str) -> dict[str, Any]:
    """A chain: urls[0] -> urls[1] -> ... (last one answers 200)."""
    return {a: (302, b) for a, b in itertools.pairwise(urls)}


def candidate(link_url: str, link_id: str = "L1", **kw: Any) -> Provenance:
    return Provenance(
        link_id=link_id,
        origin_page_url=f"{SITE}/movie/abc",
        link_url=link_url,
        link_class=LinkClass.CANDIDATE_DOWNLOAD,
        origin_domain="isaidub.com",
        **kw,
    )


def ordinary(link_url: str) -> Provenance:
    return replace(candidate(link_url, "O1"), link_class=LinkClass.ORDINARY)


def policy(
    mode: StrictMode = StrictMode.EXTERNAL_STRICT, hops: int = 3, domains: set[str] = INTERNAL
) -> NavigationPolicy:
    return NavigationPolicy.build(mode, sorted(domains), hops)


def run(
    pol: NavigationPolicy | None,
    url: str,
    prov: Provenance | None,
    routes: dict[str, Any] | None = None,
    *,
    allowed: str | None = None,
    resolver: Any = None,
    settings: HttpFetchSettings | None = None,
) -> tuple[FetchResult, list[str]]:
    fake = FakeTransport(routes)
    nets = parse_networks([allowed]) if allowed else ()
    guarded = GuardedTransport(fake, resolver=resolver or public_resolver(), allowed=nets)
    fetcher = HttpFetcher(settings or HttpFetchSettings(), transport=guarded, policy=pol)

    async def go() -> FetchResult:
        try:
            return await fetcher.fetch(
                FetchRequest(url=url, url_id=UrlRef.of(url).url_id, provenance=prov)
            )
        finally:
            await fetcher.close()

    return asyncio.run(go()), fake.requests


# --- domain matching --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "internal"),
    [
        ("https://isaidub.com/x", True),
        ("https://ISAIDUB.COM./x", True),
        ("https://www.isaidub.com:8443/x", True),
        ("http://a.b.isaidub.com/", True),
        ("https://isaidub.com.evil.example/", False),
        ("https://evilisaidub.com/", False),
        ("https://isaidub.com@evil.example/", False),
        ("https://evil.example/isaidub.com", False),
        ("https://evil.example/?u=isaidub.com", False),
    ],
)
def test_domain_matching_is_hostname_bounded(url: str, internal: bool) -> None:
    host = normalize_host(url)
    assert host is not None
    assert host_in_domains(host, frozenset(INTERNAL)) is internal


@pytest.mark.parametrize(
    "url", ["ftp://isaidub.com/", "file:///etc/passwd", "https:///x", "//x", ""]
)
def test_invalid_or_unsupported_urls_are_never_allowed(url: str) -> None:
    d = policy().decide(url, ordinary(url))
    assert d.verdict is Verdict.BLOCK_INVALID


def test_idna_allowed_domain_matches_punycode_host() -> None:
    pol = NavigationPolicy.build(StrictMode.INTERNAL_STRICT, ["bücher.example"])
    assert pol.decide("https://xn--bcher-kva.example/", ordinary("x")).allowed
    assert pol.decide("https://BÜCHER.example/", ordinary("x")).allowed


@pytest.mark.parametrize("bad", ["", "https://isaidub.com", "isaidub.com/x", "*.isaidub.com"])
def test_allowed_domain_entries_must_be_bare(bad: str) -> None:
    with pytest.raises(ValueError, match="domain"):
        NavigationPolicy.build(StrictMode.INTERNAL_STRICT, [bad])


def test_settings_require_domains_and_default_ceiling_is_3() -> None:
    assert StrictSettings().mode is None
    assert StrictSettings().max_external_redirect_hops == 3
    with pytest.raises(ValueError, match="domain"):
        StrictSettings(mode=StrictMode.INTERNAL_STRICT)
    assert NavigationPolicy.from_settings(StrictSettings()) is None
    s = StrictSettings(mode=StrictMode.EXTERNAL_STRICT, allowed_domains=["isaidub.com"])
    assert NavigationPolicy.from_settings(s).max_external_hops == 3  # type: ignore[union-attr]
    assert Settings().workers.fetch.strict.mode is None  # off by default


# --- internal strict ---------------------------------------------------------------------

INT = policy(StrictMode.INTERNAL_STRICT)


def test_internal_initial_request_to_allowed_domain_succeeds() -> None:
    r, reqs = run(INT, f"{SITE}/a", None)
    assert r.outcome is Outcome.OK
    assert reqs == [f"{SITE}/a"]
    assert r.navigation is not None
    assert r.navigation.stop_reason is None


def test_internal_redirects_cost_no_external_budget_but_obey_the_hop_ceiling() -> None:
    chain = [f"{SITE}/r{i}" for i in range(25)] + ["https://www.isaidub.com/end"]
    pol = policy(StrictMode.INTERNAL_STRICT, domains={"isaidub.com", "isaidub.net"})
    routes = redirects(*chain, "https://isaidub.net/z")
    r, reqs = run(pol, chain[0], None, routes, settings=HttpFetchSettings(max_redirects=30))
    assert r.outcome is Outcome.OK
    assert len(reqs) == 27
    assert r.navigation is not None
    assert r.navigation.external_hops_consumed == 0


@pytest.mark.parametrize(
    "dest",
    [
        "https://download-host.example/f",
        "https://ads.example/r",
        "https://isaidub.com.evil.example/",
    ],
)
def test_internal_blocks_external_redirect_before_sending(dest: str) -> None:
    r, reqs = run(INT, f"{SITE}/go", ordinary(f"{SITE}/go"), {f"{SITE}/go": (302, dest)})
    assert r.outcome is Outcome.POLICY_BLOCKED
    assert reqs == [f"{SITE}/go"]
    assert dest not in reqs
    nav = r.navigation
    assert nav is not None
    assert (nav.blocked_source_url, nav.blocked_url) == (f"{SITE}/go", dest)
    assert nav.blocked_source_domain == "isaidub.com"
    assert nav.blocked_domain is not None
    assert nav.mode is StrictMode.INTERNAL_STRICT
    assert nav.stop_reason == "external_not_permitted"
    assert nav.provenance.link_id == "O1"
    assert nav.last_fetched_url == f"{SITE}/go"
    assert r.final_url == f"{SITE}/go"  # the blocked URL is NOT reported as final


def test_internal_blocks_external_initial_request_and_candidate_class_does_not_help() -> None:
    r, reqs = run(INT, "https://evil.example/", candidate("https://evil.example/"))
    assert r.outcome is Outcome.POLICY_BLOCKED
    assert reqs == []


def test_redirect_loops_are_detected_internal_and_external() -> None:
    r, reqs = run(INT, f"{SITE}/a", None, redirects(f"{SITE}/a", f"{SITE}/b", f"{SITE}/a"))
    assert r.outcome is Outcome.REDIRECT_ERROR
    assert r.navigation is not None
    assert r.navigation.stop_reason == "redirect_loop"
    assert reqs == [f"{SITE}/a", f"{SITE}/b"]
    ext = "https://x.example/1"
    r, reqs = run(
        policy(),
        f"{SITE}/go",
        candidate(f"{SITE}/go"),
        redirects(f"{SITE}/go", ext, "https://x.example/2", ext),
    )
    assert r.outcome is Outcome.REDIRECT_ERROR
    assert r.navigation is not None
    assert r.navigation.stop_reason == "redirect_loop"
    assert reqs.count(ext) == 1


def test_unsupported_scheme_redirect_is_blocked_unsent() -> None:
    for pol in (INT, policy()):
        r, reqs = run(
            pol, f"{SITE}/a", candidate(f"{SITE}/a"), {f"{SITE}/a": (302, "ftp://isaidub.com/x")}
        )
        assert r.outcome is Outcome.POLICY_BLOCKED
        assert reqs == [f"{SITE}/a"]
        assert r.navigation.blocked_verdict is Verdict.BLOCK_INVALID  # type: ignore[union-attr]


def test_relative_and_protocol_relative_locations_resolve_against_current_url() -> None:
    routes = {f"{SITE}/a": (301, "/b"), f"{SITE}/b": (307, "//www.isaidub.com/c")}
    r, reqs = run(INT, f"{SITE}/a", None, routes)
    assert r.outcome is Outcome.OK
    assert reqs == [f"{SITE}/a", f"{SITE}/b", "https://www.isaidub.com/c"]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_all_redirect_statuses_are_policed(status: int) -> None:
    r, reqs = run(INT, f"{SITE}/a", None, {f"{SITE}/a": (status, "https://ev.example/")})
    assert r.outcome is Outcome.POLICY_BLOCKED
    assert reqs == [f"{SITE}/a"]


def test_missing_location_is_a_plain_response_not_a_redirect() -> None:
    r, reqs = run(INT, f"{SITE}/a", None, {f"{SITE}/a": (302, None)})
    assert reqs == [f"{SITE}/a"]
    assert r.outcome is not Outcome.POLICY_BLOCKED


# --- SSRF stays active -------------------------------------------------------------------


def test_ssrf_still_blocks_private_destinations_that_policy_allows() -> None:
    pol = policy(domains={"isaidub.com", "internal.example"})  # internal.example -> 10.20.30.40
    r, reqs = run(pol, f"{SITE}/a", None, {f"{SITE}/a": (302, "https://internal.example/")})
    assert r.outcome is Outcome.UNSAFE_DESTINATION
    assert reqs == [f"{SITE}/a"]
    assert r.navigation.stop_reason == "ssrf_blocked"  # type: ignore[union-attr]


def test_ssrf_blocks_loopback_and_metadata_even_in_external_strict_candidate_chain() -> None:
    for dest in ("http://127.0.0.1/", "http://169.254.169.254/latest", "http://10.0.0.5/"):
        r, reqs = run(policy(), f"{SITE}/go", candidate(f"{SITE}/go"), {f"{SITE}/go": (302, dest)})
        assert r.outcome is Outcome.UNSAFE_DESTINATION, dest
        assert dest not in reqs


def _filmhub_resolver(hostname: str, port: int) -> list[tuple[Any, ...]]:
    ip = "192.168.29.136" if hostname.endswith("filmhub.test") else "93.184.216.34"
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]


def test_filmhub_works_only_through_the_explicit_local_test_cidr() -> None:
    pol = NavigationPolicy.build(StrictMode.INTERNAL_STRICT, ["filmhub.test"])
    url = "http://catalog.filmhub.test/"
    refused, reqs = run(pol, url, None, resolver=_filmhub_resolver)
    assert refused.outcome is Outcome.UNSAFE_DESTINATION
    assert reqs == []
    ok, reqs = run(pol, url, None, resolver=_filmhub_resolver, allowed="192.168.29.136/32")
    assert ok.outcome is Outcome.OK
    assert reqs == [url]
    # the exemption is scoped: loopback is still refused
    pol2 = NavigationPolicy.build(StrictMode.INTERNAL_STRICT, ["127.0.0.1"])
    bad, _ = run(pol2, "http://127.0.0.1/", None, allowed="192.168.29.136/32")
    assert bad.outcome is Outcome.UNSAFE_DESTINATION


# --- external strict ---------------------------------------------------------------------

EXT = policy()
E1, E2, E3, E4 = (f"https://host{i}.example/d" for i in range(1, 5))


def test_internal_navigation_is_free_and_ordinary_external_link_is_blocked() -> None:
    r, _ = run(EXT, f"{SITE}/a", ordinary(f"{SITE}/a"), redirects(f"{SITE}/a", f"{SITE}/b"))
    assert r.outcome is Outcome.OK
    assert r.navigation is not None
    assert r.navigation.external_hops_consumed == 0
    r, reqs = run(EXT, E1, ordinary(E1))
    assert r.outcome is Outcome.POLICY_BLOCKED
    assert reqs == []
    assert r.navigation.stop_reason == "external_not_candidate_download"  # type: ignore[union-attr]
    # an ordinary internal link that redirects out is NOT a download flow
    r, reqs = run(EXT, f"{SITE}/p", ordinary(f"{SITE}/p"), {f"{SITE}/p": (302, E1)})
    assert r.outcome is Outcome.POLICY_BLOCKED
    assert reqs == [f"{SITE}/p"]


def test_no_provenance_means_seed_so_external_is_blocked() -> None:
    r, reqs = run(EXT, f"{SITE}/p", None, {f"{SITE}/p": (302, E1)})
    assert r.outcome is Outcome.POLICY_BLOCKED
    assert reqs == [f"{SITE}/p"]


def test_candidate_chain_counts_only_external_hops() -> None:
    chain = [f"{SITE}/movie/abc", f"{SITE}/download/abc", f"{SITE}/go/abc", E1, E2, E3]
    settings = HttpFetchSettings(max_redirects=10)  # the hop ceiling is a separate control
    r, reqs = run(EXT, chain[0], candidate(chain[0]), redirects(*chain), settings=settings)
    nav = r.navigation
    assert r.outcome is Outcome.OK
    assert reqs == chain
    assert nav is not None
    assert nav.external_hops_consumed == 3
    assert nav.max_external_hops == 3
    assert [s.hops_consumed for s in nav.steps] == [0, 0, 0, 1, 2, 3]
    assert nav.provenance.link_id == "L1"
    assert nav.provenance.link_url == chain[0]


def test_direct_external_candidate_link_is_hop_one() -> None:
    r, reqs = run(EXT, E1, candidate(E1), redirects(E1, E2))
    assert r.outcome is Outcome.OK
    assert reqs == [E1, E2]
    assert r.navigation.external_hops_consumed == 2  # type: ignore[union-attr]


def test_internal_redirect_inside_an_external_chain_is_free() -> None:
    chain = [f"{SITE}/go", E1, f"{SITE}/back", E2]
    r, reqs = run(EXT, chain[0], candidate(chain[0]), redirects(*chain))
    assert r.outcome is Outcome.OK
    assert reqs == chain
    assert r.navigation.external_hops_consumed == 2  # type: ignore[union-attr]


def test_exhaustion_blocks_before_sending_and_is_auditable() -> None:
    chain = [f"{SITE}/go", E1, E2, E3, E4]
    r, reqs = run(EXT, chain[0], candidate(chain[0]), redirects(*chain))
    assert r.outcome is Outcome.REDIRECT_BUDGET_EXHAUSTED
    assert reqs == chain[:4]
    assert E4 not in reqs
    nav = r.navigation
    assert nav is not None
    assert (nav.external_hops_consumed, nav.max_external_hops) == (3, 3)
    assert nav.blocked_url == E4
    assert nav.blocked_source_url == E3
    assert nav.last_fetched_url == E3
    assert r.final_url == E3 != nav.blocked_url
    assert nav.blocked_verdict is Verdict.BLOCK_BUDGET_EXHAUSTED
    assert nav.stop_reason == "external_hop_budget_exhausted"
    assert [s.disposition for s in nav.steps] == [Disposition.FETCHED] * 4 + [Disposition.BLOCKED]
    assert nav.steps[-1].status is None  # never fetched => never "inspected"
    assert [h.location for h in r.redirects] == chain[1:]  # complete observed chain
    assert nav.provenance.link_id == "L1"
    assert nav.provenance.origin_domain == "isaidub.com"
    assert (
        decide(
            r,
            __import__("crawler2.core.configuration", fromlist=["x"]).ExecutionQueue.HTTP,
            network_offline=False,
        ).operation.value
        == "complete"
    )
    assert p1_outcome(r.outcome) is not None


def test_configurable_ceiling_including_zero() -> None:
    chain = [f"{SITE}/go", E1, E2]
    r, reqs = run(policy(hops=1), chain[0], candidate(chain[0]), redirects(*chain))
    assert r.outcome is Outcome.REDIRECT_BUDGET_EXHAUSTED
    assert reqs == chain[:2]
    r, reqs = run(policy(hops=0), chain[0], candidate(chain[0]), redirects(*chain))
    assert r.outcome is Outcome.REDIRECT_BUDGET_EXHAUSTED
    assert reqs == chain[:1]


def test_two_candidate_links_have_independent_budgets_even_for_the_same_external_url() -> None:
    for link_id in ("L1", "L2"):
        chain = [f"{SITE}/go/{link_id}", E1, E2, E3]
        r, _ = run(EXT, chain[0], candidate(chain[0], link_id), redirects(*chain))
        assert r.outcome is Outcome.OK
        assert r.navigation is not None
        assert r.navigation.external_hops_consumed == 3
        assert r.navigation.provenance.link_id == link_id


def test_retry_resumes_the_same_budget_instead_of_resetting_it() -> None:
    chain = [f"{SITE}/go", E1, E2, E3, E4]
    routes = redirects(*chain)
    routes[E2] = httpx.ConnectError("boom")  # transport failure on the 2nd external hop
    first, _ = run(EXT, chain[0], candidate(chain[0]), routes)
    nav = first.navigation
    assert first.outcome is Outcome.NETWORK_ERROR
    assert nav is not None
    assert nav.pending_url == E2
    assert nav.external_hops_consumed == 2
    assert nav.stop_reason == "transport_failure"
    assert nav.steps[-1].disposition is Disposition.FAILED
    # (a) resume at the failed hop: not charged twice, then 3rd hop ok, 4th exhausted
    routes[E2] = (302, E3)
    second, reqs2 = run(EXT, nav.pending_url, nav.provenance, routes)
    assert second.outcome is Outcome.REDIRECT_BUDGET_EXHAUSTED
    assert second.navigation is not None
    assert reqs2 == [E2, E3]
    assert second.navigation.external_hops_consumed == 3
    # (b) restarting from the origin link with the carried provenance still does not reset
    third, reqs3 = run(EXT, chain[0], nav.provenance, routes)
    assert reqs3 == [chain[0], E1]  # 2 hops already consumed: E1 is hop 3, E2 is refused
    assert third.outcome is Outcome.REDIRECT_BUDGET_EXHAUSTED


def test_links_found_on_an_external_page_cannot_be_followed() -> None:
    """Extracted links are ORDINARY: an external page cannot seed further navigation."""
    for pol in (EXT, INT):
        r, reqs = run(pol, "https://other.example/x", ordinary("https://other.example/x"))
        assert r.outcome is Outcome.POLICY_BLOCKED
        assert reqs == []
    # even in-scope-looking redirects from an external page keep the chain's provenance
    r, _ = run(EXT, E1, candidate(E1), redirects(E1, f"{SITE}/back"))
    assert r.navigation.provenance.link_id == "L1"  # type: ignore[union-attr]


def test_provenance_survives_redirects_and_is_not_replaced_by_latest_url() -> None:
    chain = [f"{SITE}/go", E1, E2]
    prov = candidate(chain[0], chain_id="c-9")
    r, _ = run(EXT, chain[0], prov, redirects(*chain))
    p = r.navigation.provenance  # type: ignore[union-attr]
    assert (p.link_id, p.link_url, p.origin_page_url, p.chain_id) == (
        "L1",
        chain[0],
        prov.origin_page_url,
        "c-9",
    )
    assert prov.external_hops_consumed == 0  # caller's object is immutable


def test_ssrf_applies_to_external_candidate_chain_hosts() -> None:
    chain = [f"{SITE}/go", "https://internal.example/x"]  # resolves to 10.20.30.40
    r, reqs = run(EXT, chain[0], candidate(chain[0]), redirects(*chain))
    assert r.outcome is Outcome.UNSAFE_DESTINATION
    assert reqs == [chain[0]]


# --- integration with the rest of the fetch layer ---------------------------------------


def test_without_a_policy_behaviour_is_unchanged() -> None:
    chain = [f"{SITE}/a", E1, E2]
    r, reqs = run(None, chain[0], None, redirects(*chain))
    assert r.outcome is Outcome.OK
    assert r.navigation is None
    assert reqs == chain
    loop = [f"{SITE}/{i}" for i in range(12)]
    r, _ = run(None, loop[0], None, redirects(*loop))
    assert r.outcome is Outcome.REDIRECT_ERROR  # global max_redirects still applies


def test_tor_fetcher_shares_the_policed_fetch_path() -> None:
    assert "fetch" not in TorFetcher.__dict__
    assert "_run" not in TorFetcher.__dict__
    assert TorFetcher.fetch is HttpFetcher.fetch
    assert TorFetcher._run is HttpFetcher._run
    f = TorFetcher(HttpFetchSettings(), TorSettings(), policy=EXT)
    assert f._policy is EXT
