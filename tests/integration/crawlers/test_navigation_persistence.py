"""Crawler -> StorageRecorder -> Scylla navigation tables, end to end (real Scylla, test keyspace).

Needs the Scylla-side repository (``ScyllaStorage.navigation``, V008); skipped where absent.
Real policed ``HttpFetcher`` against a local server; no public network.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from antipiracy_contracts.models.web import UrlRef

from crawler2.core.configuration.settings import StrictMode
from crawler2.crawlers.http import HttpFetcher
from crawler2.crawlers.model import FetchRequest, FetchResult, Outcome
from crawler2.crawlers.policy import LinkClass, NavigationPolicy, Provenance
from crawler2.crawlers.recorder import StorageRecorder
from tests.fixtures.web import Dynamic, FixtureHandler, FixtureSite, Route, serve
from tests.integration.crawlers.conftest import HTTP_SETTINGS

pytestmark = pytest.mark.integration
SITE = "site.localhost"


def _loopback(host: str, port: int) -> list[tuple[Any, ...]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]


def _redirect(to: str):  # type: ignore[no-untyped-def]
    def handle(h: FixtureHandler) -> None:
        h.send_response(302)
        h.send_header("Location", to.replace("{P}", str(h.server.server_address[1])))
        h.send_header("Content-Length", "0")
        h.end_headers()

    return Dynamic(handle)


@pytest.fixture
def site() -> Iterator[FixtureSite]:
    routes: dict[str, Any] = {
        "/go": _redirect("http://ext1.localhost:{P}/e1"),
        "/e1": _redirect("http://ext2.localhost:{P}/e2"),
        "/e2": Route(headers={"Content-Type": "text/html"}, body=b"<html>x</html>"),
    }
    with serve(routes) as running:
        yield running


def fetch(site: FixtureSite, link_id: str, hops: int) -> tuple[str, FetchResult]:
    url = site.base_url.replace("127.0.0.1", SITE) + "/go"
    prov = Provenance(
        link_id=link_id,
        origin_page_url=f"http://{SITE}/movie",
        link_url=url,
        link_class=LinkClass.CANDIDATE_DOWNLOAD,
        origin_domain=SITE,
        chain_id=link_id,
    )
    fetcher = HttpFetcher(
        HTTP_SETTINGS,
        resolver=_loopback,
        policy=NavigationPolicy.build(StrictMode.EXTERNAL_STRICT, [SITE], hops),
    )

    async def go() -> FetchResult:
        try:
            return await fetcher.fetch(FetchRequest(url, UrlRef.of(url).url_id, provenance=prov))
        finally:
            await fetcher.close()

    return url, asyncio.run(go())


def test_recorded_navigation_round_trips_through_scylla(storage: Any, site: FixtureSite) -> None:
    storage, objects = storage
    if not hasattr(storage, "navigation"):
        pytest.skip("Scylla-side navigation repository not present in this tree")
    recorder = StorageRecorder(
        storage.fetch_attempts,
        storage.pages,
        objects,
        worker="dev-1:http:1:" + "0" * 32,
        navigation=storage.navigation,
    )
    link = f"lnk_it_{datetime.now().strftime('%H%M%S%f')}"
    url, result = fetch(site, link, hops=1)  # /go -> e1 (hop 1) -> e2 blocked: exhausted
    assert result.outcome is Outcome.REDIRECT_BUDGET_EXHAUSTED
    nav = result.navigation
    assert nav is not None
    now = datetime.fromisoformat(nav.finished_at)
    attempt = recorder.record(UrlRef.of(url), result, started_at=now, finished_at=now)
    assert attempt is not None

    row = storage.navigation.latest(link)
    assert row is not None
    assert row.recorded_at == datetime.fromisoformat(nav.finished_at)  # the traversal's time
    assert row.fetch_attempt_id == str(attempt.fetch_attempt_id.uuid)
    assert (row.link_id, row.chain_id, row.origin_domain) == (link, link, SITE)
    assert row.status == nav.status.value == "budget_exhausted"  # exact status, not the bucket
    assert row.final_status == "blocked"  # derived bucket kept beside it
    assert row.external_hops_consumed == nav.external_hops_consumed == 1
    assert row.stop_reason == nav.stop_reason == "external_hop_budget_exhausted"
    assert row.blocked_url == nav.blocked_url
    assert row.blocked_verdict == "block_budget_exhausted"
    assert row.surface == nav.surface == "http"
    assert row.finished_at == datetime.fromisoformat(nav.finished_at)
    assert row.started_at == datetime.fromisoformat(nav.started_at)
    assert row.link_kind == nav.provenance.link_kind
    assert row.strict_mode == nav.provenance.strict_mode
    assert row.resume_url == nav.provenance.resume_url
    assert row.charged_url == nav.provenance.charged_url
    assert [s["url"] for s in row.steps] == [s.url for s in nav.steps]
    assert [s.get("at") for s in row.steps] == [s.at for s in nav.steps]

    # replaying the SAME attempt (same id, same time) converges: still one row
    storage.navigation.record(
        nav, recorded_at=row.recorded_at, fetch_attempt_id=attempt.fetch_attempt_id
    )
    assert len(storage.navigation.by_link(link)) == 1
    # a second, different attempt of the same link at the SAME millisecond must not overwrite it
    other = recorder.record(UrlRef.of(url), result, started_at=now, finished_at=now)
    assert other is not None
    assert other.fetch_attempt_id != attempt.fetch_attempt_id
    ids = {r.fetch_attempt_id for r in storage.navigation.by_link(link)}
    assert ids == {str(attempt.fetch_attempt_id.uuid), str(other.fetch_attempt_id.uuid)}
    # and a later traversal of the same link is one more row
    _, again = fetch(site, link, hops=1)
    again_attempt = recorder.record(UrlRef.of(url), again, started_at=now, finished_at=now)
    assert again_attempt is not None
    assert len(storage.navigation.by_link(link)) == 3
