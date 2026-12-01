"""Crawler -> StorageRecorder -> Scylla navigation tables, end to end (real Scylla, test keyspace).

Needs the Scylla-side repository (``ScyllaStorage.navigation``, V008); skipped where absent.
Real policed ``HttpFetcher`` against a local server; no public network.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from antipiracy_contracts.models.web import FetchCapability, UrlRef

from crawler2.core.configuration.settings import StrictMode
from crawler2.crawlers.http import HttpFetcher
from crawler2.crawlers.model import FetchRequest, FetchResult, Outcome
from crawler2.crawlers.policy import (
    Disposition,
    LinkClass,
    NavigationPolicy,
    NavigationRecord,
    NavStep,
    Provenance,
    TraversalStatus,
    Verdict,
)
from crawler2.crawlers.recorder import StorageRecorder
from crawler2.storage.errors import InvalidRecordError, StorageError, StorageUnavailableError
from crawler2.storage.scylla.navigation import final_status
from tests.fixtures.web import Dynamic, FixtureHandler, FixtureSite, Route, serve
from tests.integration.crawlers.conftest import HTTP_SETTINGS

pytestmark = pytest.mark.integration
SITE = "site.localhost"


def _port(h: FixtureHandler) -> int:
    addr: Any = h.server.server_address
    return int(addr[1])


def _loopback(host: str, port: int) -> list[tuple[Any, ...]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]


def _redirect(to: str):  # type: ignore[no-untyped-def]
    def handle(h: FixtureHandler) -> None:
        h.send_response(302)
        h.send_header("Location", to.replace("{P}", str(_port(h))))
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


# --- field-by-field qualification (Phase 4): real recorder -> real repository -> readback ---

_T0 = "2026-11-29T10:00:00.123+00:00"
_T1 = "2026-11-29T10:00:00.456+00:00"


def _step(
    url: str,
    disposition: Disposition,
    verdict: Verdict,
    status: int | None,
    external: bool,
    hops: int,
    at: str,
) -> NavStep:
    return NavStep(
        url=url,
        disposition=disposition,
        verdict=verdict,
        reason=f"why {url}",
        status=status,
        external=external,
        hops_consumed=hops,
        at=at,
    )


def _full_record(
    link: str, status: TraversalStatus = TraversalStatus.BUDGET_EXHAUSTED
) -> NavigationRecord:
    prov = Provenance(
        link_id=link,
        origin_page_url=f"http://{SITE}/movie/1",
        link_url=f"http://{SITE}/dl/1",
        link_class=LinkClass.CANDIDATE_DOWNLOAD,
        origin_domain=SITE,
        chain_id=f"chain_{link}",
        external_hops_consumed=2,
        charged_url="http://ext1.example/e1",
        resume_url="http://ext2.example/e2",
        link_kind="download_candidate",
        classification_confidence=0.875,
        strict_mode="external_strict",
        max_external_hops=2,
    )
    return NavigationRecord(
        mode=StrictMode.EXTERNAL_STRICT,
        provenance=prov,
        max_external_hops=2,
        steps=(
            _step(
                f"http://{SITE}/dl/1",
                Disposition.FETCHED,
                Verdict.ALLOW_INTERNAL,
                302,
                False,
                0,
                _T0,
            ),
            _step(
                "http://ext1.example/e1",
                Disposition.FETCHED,
                Verdict.ALLOW_EXTERNAL_DOWNLOAD,
                302,
                True,
                1,
                _T0,
            ),
            _step(
                "http://ext2.example/e2",
                Disposition.FAILED,
                Verdict.ALLOW_EXTERNAL_DOWNLOAD,
                None,
                True,
                2,
                _T1,
            ),
            _step(
                "http://ext3.example/e3",
                Disposition.BLOCKED,
                Verdict.BLOCK_BUDGET_EXHAUSTED,
                None,
                True,
                2,
                _T1,
            ),
        ),
        last_fetched_url="http://ext1.example/e1",
        blocked_source_url="http://ext2.example/e2",
        blocked_url="http://ext3.example/e3",
        blocked_source_domain="ext2.example",
        blocked_domain="ext3.example",
        blocked_verdict=Verdict.BLOCK_BUDGET_EXHAUSTED,
        stop_reason="external_hop_budget_exhausted",
        pending_url="http://ext2.example/e2",
        status=status,
        started_at=_T0,
        finished_at=_T1,
        surface="browser",
    )


@pytest.fixture
def nav_recorder(storage: Any) -> tuple[Any, StorageRecorder]:
    stor, objects = storage
    if not hasattr(stor, "navigation"):
        pytest.skip("Scylla-side navigation repository not present in this tree")
    rec = StorageRecorder(
        stor.fetch_attempts,
        stor.pages,
        objects,
        worker="dev-1:http:1:" + "0" * 32,
        navigation=stor.navigation,
    )
    return stor, rec


def _result(record: NavigationRecord) -> FetchResult:
    return FetchResult(
        outcome=Outcome.REDIRECT_BUDGET_EXHAUSTED,
        capability=FetchCapability.HTTP,
        requested_url=record.provenance.link_url,
        navigation=record,
    )


def test_every_phase3_field_survives_the_real_repository(nav_recorder: Any) -> None:
    stor, rec = nav_recorder
    link = f"lnk_f_{datetime.now().strftime('%H%M%S%f')}"
    nav = _full_record(link)
    ref = UrlRef.of(nav.provenance.link_url)
    attempt = rec.record(
        ref,
        _result(nav),
        started_at=datetime.fromisoformat(_T0),
        finished_at=datetime.fromisoformat(_T1),
    )
    assert attempt is not None
    row = stor.navigation.latest(link)
    assert row is not None
    p = nav.provenance
    assert row.link_id == p.link_id
    assert row.chain_id == p.chain_id
    assert row.origin_domain == p.origin_domain
    assert row.origin_page_url == p.origin_page_url
    assert row.link_url == p.link_url
    assert row.link_class == p.link_class.value
    assert row.mode == nav.mode.value
    assert row.max_external_hops == nav.max_external_hops == 2
    assert row.external_hops_consumed == p.external_hops_consumed == 2
    assert row.last_fetched_url == nav.last_fetched_url
    assert row.stop_reason == nav.stop_reason
    assert row.blocked_url == nav.blocked_url
    assert row.blocked_domain == nav.blocked_domain
    assert row.blocked_verdict == nav.blocked_verdict.value  # type: ignore[union-attr]
    assert row.pending_url == nav.pending_url
    assert row.status == "budget_exhausted"
    assert row.final_status == "blocked"
    assert row.surface == "browser"
    assert row.link_kind == p.link_kind
    assert row.classification_confidence == pytest.approx(0.875)
    assert row.strict_mode == p.strict_mode
    assert row.resume_url == p.resume_url
    assert row.charged_url == p.charged_url
    assert row.started_at == datetime.fromisoformat(_T0)
    assert row.finished_at == datetime.fromisoformat(_T1)
    assert row.recorded_at == datetime.fromisoformat(_T1)  # original finished_at, not "now"
    for stamp in (row.started_at, row.finished_at, row.recorded_at):
        assert stamp is not None
        assert stamp.tzinfo is not None
        assert stamp.utcoffset() == UTC.utcoffset(None)
    assert row.fetch_attempt_id == str(attempt.fetch_attempt_id.uuid)
    assert len(row.steps) == len(nav.steps) == 4
    for stored, original in zip(row.steps, nav.steps, strict=True):
        assert stored == {
            "url": original.url,
            "disposition": original.disposition.value,
            "verdict": original.verdict.value,
            "reason": original.reason,
            "status": original.status,
            "external": original.external,
            "hops_consumed": original.hops_consumed,
            "at": original.at,
        }


def test_sparse_record_reads_back_with_nones(nav_recorder: Any) -> None:
    stor, rec = nav_recorder
    link = f"lnk_s_{datetime.now().strftime('%H%M%S%f')}"
    nav = NavigationRecord(
        mode=StrictMode.INTERNAL_ONLY
        if hasattr(StrictMode, "INTERNAL_ONLY")
        else StrictMode.EXTERNAL_STRICT,
        provenance=Provenance(
            link_id=link,
            origin_page_url=f"http://{SITE}/m",
            link_url=f"http://{SITE}/x",
            origin_domain=SITE,
        ),  # empty chain_id, every optional None
        max_external_hops=0,
        status=TraversalStatus.SUCCESS,
        started_at=_T0,
        finished_at=_T1,
    )
    assert (
        rec.record(
            UrlRef.of(nav.provenance.link_url),
            _result(nav),
            started_at=datetime.fromisoformat(_T0),
            finished_at=datetime.fromisoformat(_T1),
        )
        is not None
    )
    row = stor.navigation.latest(link)
    assert row is not None
    assert (row.status, row.final_status) == ("success", "completed")
    assert row.chain_id == ""
    for name in (
        "resume_url",
        "charged_url",
        "pending_url",
        "blocked_url",
        "blocked_domain",
        "blocked_verdict",
        "stop_reason",
        "last_fetched_url",
        "link_kind",
        "classification_confidence",
        "strict_mode",
    ):
        assert getattr(row, name) in (None, ""), name
    assert row.steps == ()


@pytest.mark.parametrize("status", list(TraversalStatus))
def test_all_seven_statuses_keep_exact_value_and_derived_bucket(
    nav_recorder: Any, status: TraversalStatus
) -> None:
    stor, rec = nav_recorder
    link = f"lnk_{status.value}_{datetime.now().strftime('%H%M%S%f')}"
    nav = replace(_full_record(link), status=status)
    assert (
        rec.record(
            UrlRef.of(nav.provenance.link_url),
            _result(nav),
            started_at=datetime.fromisoformat(_T0),
            finished_at=datetime.fromisoformat(_T1),
        )
        is not None
    )
    row = stor.navigation.latest(link)
    assert row is not None
    assert row.status == status.value
    assert row.final_status == final_status(nav)


class _Failing:
    """Navigation repository stand-in: raises on record(); captures what it was given."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.calls: list[dict[str, Any]] = []

    def record(
        self, record: NavigationRecord, *, recorded_at: datetime, fetch_attempt_id: Any = None
    ) -> None:
        self.calls.append({"recorded_at": recorded_at, "fetch_attempt_id": fetch_attempt_id})
        raise self.exc


def _recorder_with(stor: Any, objects: Any, nav_repo: Any) -> StorageRecorder:
    return StorageRecorder(
        stor.fetch_attempts,
        stor.pages,
        objects,
        worker="dev-1:http:1:" + "0" * 32,
        navigation=nav_repo,
    )


def test_storage_outage_propagates_and_invalid_record_is_dropped(storage: Any) -> None:
    stor, objects = storage
    link = f"lnk_e_{datetime.now().strftime('%H%M%S%f')}"
    nav = _full_record(link)
    ref = UrlRef.of(nav.provenance.link_url)
    t0, t1 = datetime.fromisoformat(_T0), datetime.fromisoformat(_T1)

    outage = _Failing(StorageUnavailableError("scylla down"))
    with pytest.raises(StorageUnavailableError):  # retryable: the runtime defers the task
        _recorder_with(stor, objects, outage).record(
            ref, _result(nav), started_at=t0, finished_at=t1
        )
    # the id and the original completion time handed to the repository are the attempt's own
    assert outage.calls[0]["recorded_at"] == t1
    assert outage.calls[0]["fetch_attempt_id"] is not None

    invalid = _Failing(InvalidRecordError("empty link_id"))
    attempt = _recorder_with(stor, objects, invalid).record(
        ref, _result(nav), started_at=t0, finished_at=t1
    )
    assert attempt is not None  # logged and dropped: never an endless re-fetch loop
    assert len(invalid.calls) == 1  # and not retried in-process

    # a generic StorageError is not mistaken for an invalid record
    with pytest.raises(StorageError):
        _recorder_with(stor, objects, _Failing(StorageError("boom"))).record(
            ref, _result(nav), started_at=t0, finished_at=t1
        )


def test_distinct_fetches_get_distinct_attempt_ids_and_none_is_recorded_without_navigation(
    nav_recorder: Any,
) -> None:
    stor, rec = nav_recorder
    link = f"lnk_i_{datetime.now().strftime('%H%M%S%f')}"
    nav = _full_record(link)
    ref = UrlRef.of(nav.provenance.link_url)
    t0, t1 = datetime.fromisoformat(_T0), datetime.fromisoformat(_T1)
    a = rec.record(ref, _result(nav), started_at=t0, finished_at=t1)
    b = rec.record(ref, _result(nav), started_at=t0, finished_at=t1)
    assert a is not None
    assert b is not None
    assert a.fetch_attempt_id != b.fetch_attempt_id
    assert len(stor.navigation.by_link(link)) == 2
    # no navigation record on the result -> nothing is written to the navigation tables
    plain = replace(_result(nav), navigation=None)
    assert rec.record(ref, plain, started_at=t0, finished_at=t1) is not None
    assert len(stor.navigation.by_link(link)) == 2
