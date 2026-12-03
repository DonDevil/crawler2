"""Redirect-hop counting: initial request = hop 0, every redirect transition = 1 hop (same-origin
or cross-origin), three allowed, the fourth blocked before it is requested. Fake transport only:
each test asserts the exact requests the transport received."""

from __future__ import annotations

import pytest

from crawler2.core.configuration.settings import (
    BrowserSettings,
    HttpFetchSettings,
    StrictMode,
)
from crawler2.core.redirects import DEFAULT_MAX_REDIRECT_HOPS, transition_allowed
from crawler2.crawlers.model import Outcome
from crawler2.crawlers.policy import TraversalStatus
from tests.unit.crawlers.test_strict_policy import (
    E1,
    E2,
    EXT,
    SITE,
    _filmhub_resolver,
    candidate,
    policy,
    redirects,
    run,
)

A = [f"{SITE}/h{i}" for i in range(6)]  # same-origin
X = [f"https://host{i}.example/x" for i in range(6)]  # all different origins
MIXED = [A[0], A[1], X[0], A[2], X[1], A[3]]


def test_default_ceiling_is_three_everywhere() -> None:
    assert DEFAULT_MAX_REDIRECT_HOPS == 3
    assert HttpFetchSettings().max_redirects == 3
    assert BrowserSettings().max_redirects == 3
    assert [transition_allowed(n, 3) for n in range(5)] == [True, True, True, False, False]
    assert transition_allowed(0, 0) is False  # a zero ceiling forbids even the first redirect


@pytest.mark.parametrize("chain_name", ["same", "cross", "mixed"])
@pytest.mark.parametrize("transitions", [0, 1, 2, 3])
def test_up_to_three_transitions_are_followed(chain_name: str, transitions: int) -> None:
    base = {"same": A, "cross": X, "mixed": MIXED}[chain_name]
    chain = base[: transitions + 1]  # transitions=0 -> just the initial request
    r, reqs = run(None, chain[0], None, redirects(*chain))
    assert r.outcome is Outcome.OK
    assert reqs == chain  # the initial request plus one request per transition
    assert len(r.redirects) == transitions
    assert r.final_url == chain[-1]


@pytest.mark.parametrize("chain_name", ["same", "cross", "mixed"])
def test_fourth_transition_is_blocked_before_it_is_requested(chain_name: str) -> None:
    chain = {"same": A, "cross": X, "mixed": MIXED}[chain_name][:6]
    r, reqs = run(None, chain[0], None, redirects(*chain))
    assert r.outcome is Outcome.REDIRECT_ERROR
    assert reqs == chain[:4]  # hop 0 + three followed transitions; the 4th target is never sent
    assert [h.location for h in r.redirects] == chain[1:5]  # evidence keeps the refused target
    assert r.status == 302


def test_loop_is_a_redirect_error_before_the_ceiling() -> None:
    routes = {A[0]: (302, A[1]), A[1]: (302, A[0])}
    r, reqs = run(None, A[0], None, routes)
    assert r.outcome is Outcome.REDIRECT_ERROR
    assert reqs == [A[0], A[1]]


def test_unsupported_scheme_is_refused() -> None:
    r, reqs = run(None, A[0], None, {A[0]: (302, "ftp://host.example/f")})
    assert r.outcome is Outcome.REDIRECT_ERROR
    assert reqs == [A[0]]


def test_redirect_to_a_private_address_is_refused_and_counts_nothing_extra() -> None:
    r, reqs = run(
        None,
        A[0],
        None,
        {A[0]: (302, A[1]), A[1]: (302, "http://127.0.0.1/admin")},
    )
    assert r.outcome is Outcome.UNSAFE_DESTINATION
    assert reqs == [A[0], A[1]]  # the SSRF guard still screens every hop


def test_configurable_ceiling() -> None:
    chain = A[:6]
    r, reqs = run(
        None, chain[0], None, redirects(*chain), settings=HttpFetchSettings(max_redirects=5)
    )
    assert (r.outcome, len(reqs)) == (Outcome.OK, 6)
    r, reqs = run(
        None, chain[0], None, redirects(*chain), settings=HttpFetchSettings(max_redirects=0)
    )
    assert (r.outcome, len(reqs)) == (Outcome.REDIRECT_ERROR, 1)


# --- strict policy: the ceiling applies besides the external budget ----------------------------


@pytest.mark.parametrize("mode", [StrictMode.INTERNAL_STRICT, StrictMode.EXTERNAL_STRICT])
def test_strict_internal_chain_three_ok_fourth_blocked(mode: StrictMode) -> None:
    pol = policy(mode)
    r, reqs = run(pol, A[0], None, redirects(*A[:4]))
    assert r.outcome is Outcome.OK
    assert reqs == A[:4]
    r, reqs = run(pol, A[0], None, redirects(*A[:6]))
    assert r.outcome is Outcome.REDIRECT_ERROR
    assert reqs == A[:4]
    nav = r.navigation
    assert nav is not None
    assert nav.stop_reason == "redirect_limit_exceeded"
    assert nav.status is TraversalStatus.REDIRECT_LIMIT
    assert nav.external_hops_consumed == 0  # internal hops never touched the external budget
    assert [s.url for s in nav.steps if s.disposition.value == "fetched"] == A[:4]


def test_strict_mixed_chain_counts_internal_and_external_transitions_together() -> None:
    chain = [A[0], A[1], E1, A[2], E2]  # 4 transitions: 2 external, 2 internal
    link = chain[0]
    r, reqs = run(EXT, chain[0], candidate(link), redirects(*chain))
    assert r.outcome is Outcome.REDIRECT_ERROR
    assert reqs == chain[:4]
    assert r.navigation is not None
    assert r.navigation.stop_reason == "redirect_limit_exceeded"
    assert r.navigation.external_hops_consumed == 1  # E1 only; E2 was never requested


def test_strict_external_budget_still_fires_first_when_it_is_lower() -> None:
    pol = policy(hops=1)
    chain = [A[0], E1, X[2]]
    r, reqs = run(pol, chain[0], candidate(chain[0]), redirects(*chain))
    assert r.outcome is Outcome.REDIRECT_BUDGET_EXHAUSTED
    assert reqs == chain[:2]


def test_strict_loop_keeps_its_own_stop_reason() -> None:
    r, _ = run(policy(), A[0], None, {A[0]: (302, A[1]), A[1]: (302, A[0])})
    assert r.navigation is not None
    assert r.navigation.stop_reason == "redirect_loop"


def test_strict_unsafe_destination_is_still_refused() -> None:
    chain = [A[0], "https://internal.example/x"]  # resolves to a private address
    r, reqs = run(EXT, chain[0], candidate(chain[0]), redirects(*chain))
    assert r.outcome is Outcome.UNSAFE_DESTINATION
    assert reqs == [chain[0]]


# --- FilmHub (synthetic, resolves to the explicit local test CIDR) -----------------------------

FH = "http://catalog.filmhub.test"
FILMHUB = [
    f"{FH}/m/1",
    f"{FH}/wait/1",
    "http://cdn.filmhub.test/dl/1",
    "http://cdn.filmhub.test/f.mp4",
]


def test_filmhub_wait_page_chain_within_the_ceiling() -> None:
    pol = policy(StrictMode.INTERNAL_STRICT, domains={"filmhub.test"})
    r, reqs = run(
        pol, FILMHUB[0], None, redirects(*FILMHUB),
        resolver=_filmhub_resolver, allowed="192.168.29.136/32",
    )  # fmt: skip
    assert r.outcome is Outcome.OK
    assert reqs == FILMHUB
    assert len(r.redirects) == 3


def test_filmhub_fourth_hop_blocked_with_local_cidr_scoped() -> None:
    extra = [*FILMHUB[:3], f"{FH}/again", f"{FH}/end"]
    pol = policy(StrictMode.INTERNAL_STRICT, domains={"filmhub.test"})
    r, reqs = run(
        pol, extra[0], None, redirects(*extra),
        resolver=_filmhub_resolver, allowed="192.168.29.136/32",
    )  # fmt: skip
    assert r.outcome is Outcome.REDIRECT_ERROR
    assert reqs == extra[:4]
    assert r.navigation is not None
    assert r.navigation.stop_reason == "redirect_limit_exceeded"


def test_every_traversal_status_has_a_persisted_coarse_bucket() -> None:
    """redirect_limit must not raise KeyError when a navigation record is persisted."""
    from crawler2.crawlers.policy import TraversalStatus
    from crawler2.storage.scylla.navigation import _COARSE

    assert set(TraversalStatus) == set(_COARSE)
    assert _COARSE[TraversalStatus.REDIRECT_LIMIT] == "stopped"
