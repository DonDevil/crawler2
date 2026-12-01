"""Phase 3 end to end: extraction event -> classification -> Redis frontier -> real worker
runtime -> policed HTTP fetch -> NavigationRecord.

Real Redis frontier (test db, own namespace, audited at teardown), the real ``WorkerRuntime``
and ``HttpFetcher`` with the real SSRF stack, a local deterministic server. Hosts are
``*.localhost`` names mapped to loopback by a test resolver. No Scylla, no public network.
"""

from __future__ import annotations

import asyncio
import socket
import threading
from collections.abc import Iterator
from typing import Any

import pytest
from antipiracy_contracts.digests import ContentDigest
from antipiracy_contracts.events import new_event
from antipiracy_contracts.events.web import UrlsDiscovered
from antipiracy_contracts.ids import PageVersionId
from antipiracy_contracts.models.web import DiscoveredLink, LinkRelation, UrlRef

from crawler2.core.configuration import ExecutionQueue
from crawler2.core.configuration.settings import DiscoverySettings, StrictMode
from crawler2.crawlers.http import HttpFetcher
from crawler2.crawlers.model import Outcome
from crawler2.crawlers.policy import NavigationPolicy, Provenance, TraversalStatus
from crawler2.discovery.admission import Admitter, LinkAdmissionService, Scope
from tests.fixtures.web import Dynamic, FixtureHandler, FixtureSite, Route, serve
from tests.integration.crawlers.conftest import (
    HTTP_SETTINGS,
    FrontierFactory,
    MemoryRecorder,
    run_until_idle,
    runtime,
)
from tests.unit.discovery.test_admission import PRODUCER, T0, Pages
from tests.unit.filtering.fakes import MemoryDiscovery
from tests.unit.filtering.test_store import _item  # noqa: F401  (keeps fakes import-compatible)

pytestmark = pytest.mark.integration
HTTP = ExecutionQueue.HTTP
SITE = "site.localhost"


def _port(h: FixtureHandler) -> int:
    addr: Any = h.server.server_address
    return int(addr[1])


def _loopback(host: str, port: int) -> list[tuple[Any, ...]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]


def _redirect(to: str):  # type: ignore[no-untyped-def]
    def handle(h: FixtureHandler) -> None:
        target = to.replace("{P}", str(_port(h)))
        h.send_response(302)
        h.send_header("Location", target)
        h.send_header("Content-Length", "0")
        h.end_headers()

    return Dynamic(handle)


class Flaky:
    """Drops the connection the first time it is hit, then redirects (transport failure)."""

    def __init__(self, to: str) -> None:
        self.to = to
        self.hits = 0
        self.lock = threading.Lock()

    def route(self) -> Dynamic:
        def handle(h: FixtureHandler) -> None:
            with self.lock:
                self.hits += 1
                first = self.hits == 1
            if first:
                h.connection.close()
                return
            _redirect(self.to).handle(h)

        return Dynamic(handle)


def ext(n: int) -> str:
    return f"http://ext{n}.localhost:{{P}}/e{n}"


@pytest.fixture
def flaky() -> Flaky:
    return Flaky(ext(3))


@pytest.fixture
def site(flaky: Flaky) -> Iterator[FixtureSite]:
    routes: dict[str, Any] = {
        "/movie": Route(headers={"Content-Type": "text/html"}, body=b"<html>movie</html>"),
        "/go": _redirect(ext(1)),
        "/go2": _redirect(ext(1)),
        "/e1": _redirect(ext(2)),
        "/e2": flaky.route(),
        "/e3": _redirect(ext(4)),
        "/e4": _redirect(ext(5)),
        "/e5": Route(headers={"Content-Type": "text/html"}, body=b"<html>end</html>"),
    }
    with serve(routes) as running:
        yield running


def page_event(port: int, links: list[tuple[str, str | None]]) -> Any:
    from antipiracy_contracts.ids import ObservationId as O

    page = UrlRef.of(f"http://{SITE}:{port}/movie")
    payload = UrlsDiscovered(
        page_observation_id=O.new(),
        page=page,
        page_version_id=PageVersionId.of(page.url_id, ContentDigest.of_bytes(b"x")),
        links=tuple(
            DiscoveredLink(target=UrlRef.of(u), relation=LinkRelation.ANCHOR, anchor_text=t)
            for u, t in links
        ),
    )
    return new_event(payload, producer=PRODUCER, occurred_at=T0)


def admit_page(
    frontier: Any, mode: StrictMode, port: int, links: list[tuple[str, str | None]]
) -> LinkAdmissionService:
    from tests.unit.discovery.test_admission import _holder

    repo = MemoryDiscovery()
    holder = _holder([])
    admitter = Admitter(
        frontier=frontier,
        discovery=repo,
        holder=holder,
        settings=DiscoverySettings(),
        decision_ttl_s=3600,
    )
    policy = NavigationPolicy.build(mode, [SITE], 3)
    svc = LinkAdmissionService(
        admitter,
        Scope(repo, refresh_s=0.0),
        Pages(),  # type: ignore[arg-type]
        repo,
        holder,
        policy=policy,
    )
    svc.handle(page_event(port, links))
    return svc


def fetcher(mode: StrictMode) -> HttpFetcher:
    return HttpFetcher(
        HTTP_SETTINGS, resolver=_loopback, policy=NavigationPolicy.build(mode, [SITE], 3)
    )


def run(frontier: Any, mode: StrictMode, recorder: MemoryRecorder) -> None:
    rt = runtime(frontier, HTTP, fetcher(mode), recorder, concurrency=4)
    asyncio.run(run_until_idle(rt, frontier, HTTP, timeout=60))


def links(port: int) -> list[tuple[str, str | None]]:
    return [
        (f"http://{SITE}:{port}/go", "Download"),
        (f"http://{SITE}:{port}/go2", "Download"),
        (f"http://ads-one.localhost:{port}/ad", "Download now"),
        (f"http://other.localhost:{port}/page", "Interesting"),
    ]


def seen(site: FixtureSite, path: str) -> int:
    return len(site.state.requests_to(path))


def test_internal_strict_blocks_external_redirect_and_never_queues_externals(
    site: FixtureSite, make_frontier: FrontierFactory
) -> None:  # Scenario A
    frontier = make_frontier()
    port = int(site.base_url.rsplit(":", 1)[1])
    svc = admit_page(frontier, StrictMode.INTERNAL_STRICT, port, links(port))
    assert frontier.stats().active_tasks == 2  # /go and /go2 only; ad + other never queued
    assert {b["destination_url"].split("/")[-1] for b in svc.blocked_log} == {"ad", "page"}
    rec = MemoryRecorder()
    run(frontier, StrictMode.INTERNAL_STRICT, rec)
    assert [r.outcome for r in rec.results] == [Outcome.POLICY_BLOCKED] * 2
    assert seen(site, "/e1") == 0  # the blocked redirect target was never requested
    assert seen(site, "/ad") == 0
    assert seen(site, "/page") == 0
    nav = rec.results[0].navigation
    assert nav is not None
    assert nav.status is TraversalStatus.POLICY_BLOCKED
    assert nav.blocked_domain == "ext1.localhost"


def test_external_strict_budget_is_per_link_survives_retry_and_stops_before_the_blocked_request(
    site: FixtureSite, make_frontier: FrontierFactory, flaky: Flaky
) -> None:  # Scenarios B, D, E
    frontier = make_frontier(max_attempts=3)
    port = int(site.base_url.rsplit(":", 1)[1])
    admit_page(frontier, StrictMode.EXTERNAL_STRICT, port, links(port))
    assert frontier.stats().active_tasks == 2  # two candidate links, same chain, two tasks
    rec = MemoryRecorder()
    run(frontier, StrictMode.EXTERNAL_STRICT, rec)

    by_link: dict[str, list[Any]] = {}
    for r in rec.results:
        assert r.navigation is not None
        by_link.setdefault(r.navigation.provenance.link_id, []).append(r)
    assert len(by_link) == 2  # distinct stable link ids
    for results in by_link.values():
        final = results[-1]
        assert final.outcome is Outcome.REDIRECT_BUDGET_EXHAUSTED
        nav = final.navigation
        assert nav.status is TraversalStatus.BUDGET_EXHAUSTED
        assert (nav.external_hops_consumed, nav.max_external_hops) == (3, 3)
        assert nav.blocked_url is not None
        assert nav.blocked_url.endswith("/e4")
        assert nav.provenance.origin_domain == SITE
        assert nav.provenance.link_class.value == "candidate_download"

    # the 4th external hop (/e4) was never requested, by either link, in any attempt
    assert seen(site, "/e4") == 0
    # one link hit the flaky /e2 first (connection dropped): its retry RESUMED at /e2 with the
    # hops already consumed, so /e1 was not re-walked for that link and nothing was charged twice
    assert flaky.hits >= 2
    retried = [rs for rs in by_link.values() if len(rs) > 1]
    assert len(retried) == 1
    first = retried[0][0]
    assert first.outcome in (Outcome.NETWORK_ERROR, Outcome.INVALID_RESPONSE)
    assert first.navigation.pending_url.endswith("/e2")
    assert first.navigation.external_hops_consumed == 2
    assert seen(site, "/e1") == 2  # once per link, never a third time for the retry
    # ad / unrelated external links were never queued, so never requested
    assert seen(site, "/ad") == 0
    assert seen(site, "/page") == 0
    # same external URL (e1) from two links: both traversals ran independently to exhaustion
    assert seen(site, "/e3") == 2


def test_navigation_record_contract_is_json_serialisable(
    site: FixtureSite, make_frontier: FrontierFactory
) -> None:
    import json

    frontier = make_frontier()
    port = int(site.base_url.rsplit(":", 1)[1])
    admit_page(frontier, StrictMode.EXTERNAL_STRICT, port, links(port)[:1])
    rec = MemoryRecorder()
    run(frontier, StrictMode.EXTERNAL_STRICT, rec)
    nav = rec.results[-1].navigation
    assert nav is not None
    doc = json.loads(json.dumps(nav.to_dict()))
    assert {"link_id", "origin_domain", "origin_page_url", "link_url", "steps", "status"} <= set(
        doc
    )
    assert doc["surface"] == "http"
    assert Provenance.from_json(nav.resume_provenance().to_json()).link_id == doc["link_id"]
