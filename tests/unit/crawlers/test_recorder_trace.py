"""TC-055: the events one recorded attempt causes start a shared correlation chain."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from antipiracy_contracts.models.blobs import BlobRef
from antipiracy_contracts.models.web import FetchCapability, UrlRef

from crawler2.crawlers.model import FetchResult, Outcome
from crawler2.crawlers.recorder import StorageRecorder


class _Sink:
    def __init__(self) -> None:
        self.events: list[Any] = []
        self.kw: list[dict[str, Any]] = []

    def record(self, row: Any, *, event: Any = None, **kw: Any) -> None:
        self.events.append(event)
        self.kw.append(kw)


class _Objects:
    def put(self, data: bytes, *, media_type: str | None = None) -> BlobRef:
        from antipiracy_contracts.digests import ContentDigest

        return BlobRef(
            uri="s3://bucket/key",
            digest=ContentDigest.of_bytes(data),
            size_bytes=len(data),
            media_type=media_type or "text/html",
        )


def test_fetch_completed_and_page_observed_share_one_correlation_id() -> None:
    attempts, pages = _Sink(), _Sink()
    recorder = StorageRecorder(attempts, pages, _Objects(), worker="dev-1:http:1:" + "0" * 32)  # type: ignore[arg-type]
    url = UrlRef.of("http://example.com/")
    result = FetchResult(
        outcome=Outcome.OK,
        capability=FetchCapability.HTTP,
        requested_url=url.url,
        final_url=url.url,
        status=200,
        content_type="text/html",
        body=b"<html>hi</html>",
    )
    now = datetime.now(UTC)
    recorder.record(url, result, started_at=now, finished_at=now)
    fetch, page = attempts.events[0], pages.events[0]
    assert fetch.correlation_id is not None
    assert fetch.correlation_id == page.correlation_id


def test_a_task_without_a_stored_correlation_id_gets_one_per_attempt() -> None:
    attempts, pages = _Sink(), _Sink()
    recorder = StorageRecorder(attempts, pages, _Objects(), worker="dev-1:http:1:" + "0" * 32)  # type: ignore[arg-type]
    url = UrlRef.of("http://example.com/")
    result = FetchResult(
        outcome=Outcome.TIMEOUT, capability=FetchCapability.HTTP, requested_url=url.url
    )
    now = datetime.now(UTC)
    recorder.record(url, result, started_at=now, finished_at=now)
    recorder.record(url, result, started_at=now, finished_at=now)
    first, second = (e.correlation_id for e in attempts.events)
    assert first is not None
    assert first != second
    assert pages.events == [], "no body: no page observation"


def test_retries_of_one_task_share_its_correlation_id_and_differ_in_attempt_id() -> None:
    from antipiracy_contracts.ids import CorrelationId

    attempts, pages = _Sink(), _Sink()
    recorder = StorageRecorder(attempts, pages, _Objects(), worker="dev-1:http:1:" + "0" * 32)  # type: ignore[arg-type]
    url = UrlRef.of("http://example.com/")
    result = FetchResult(
        outcome=Outcome.TIMEOUT, capability=FetchCapability.HTTP, requested_url=url.url
    )
    now = datetime.now(UTC)
    task = CorrelationId.new()
    a1 = recorder.record(
        url, result, started_at=now, finished_at=now, correlation_id=task, attempt_number=1
    )
    a2 = recorder.record(
        url, result, started_at=now, finished_at=now, correlation_id=task, attempt_number=2
    )
    assert a1 is not None
    assert a2 is not None
    assert a1.fetch_attempt_id != a2.fetch_attempt_id
    assert [e.correlation_id for e in attempts.events] == [task, task]
    assert [(k["correlation_id"], k["attempt_number"]) for k in attempts.kw] == [
        (task, 1),
        (task, 2),
    ]


def test_both_events_of_an_attempt_carry_the_tasks_crawl_job_and_stay_distinct_per_task() -> None:
    from antipiracy_contracts.ids import CorrelationId, CrawlJobId

    attempts, pages = _Sink(), _Sink()
    recorder = StorageRecorder(attempts, pages, _Objects(), worker="dev-1:http:1:" + "0" * 32)  # type: ignore[arg-type]
    url = UrlRef.of("http://example.com/")
    result = FetchResult(
        outcome=Outcome.OK,
        capability=FetchCapability.HTTP,
        requested_url=url.url,
        final_url=url.url,
        status=200,
        content_type="text/html",
        body=b"<html>hi</html>",
    )
    now = datetime.now(UTC)
    job_a, job_b = CrawlJobId.new(), CrawlJobId.new()
    recorder.record(
        url, result, started_at=now, finished_at=now,
        correlation_id=CorrelationId.new(), crawl_job_id=job_a,
    )  # fmt: skip
    recorder.record(
        url, result, started_at=now, finished_at=now,
        correlation_id=CorrelationId.new(), crawl_job_id=job_b,
    )  # fmt: skip
    recorder.record(url, result, started_at=now, finished_at=now)  # task without a job
    fetches, observed = attempts.events, pages.events
    assert [e.crawl_job_id for e in fetches] == [job_a, job_b, None]
    assert [e.crawl_job_id for e in observed] == [job_a, job_b, None]
    assert len({e.correlation_id for e in fetches}) == 3  # distinct tasks, one job each


def test_the_job_reaches_the_attempt_repository_not_only_the_events() -> None:
    from antipiracy_contracts.ids import CrawlJobId

    attempts, pages = _Sink(), _Sink()
    recorder = StorageRecorder(attempts, pages, _Objects(), worker="dev-1:http:1:" + "0" * 32)  # type: ignore[arg-type]
    url = UrlRef.of("http://example.com/")
    result = FetchResult(
        outcome=Outcome.NETWORK_ERROR,
        capability=FetchCapability.HTTP,
        requested_url=url.url,
        final_url=None,
        status=None,
        content_type=None,
        body=None,
    )
    now = datetime.now(UTC)
    job = CrawlJobId.new()
    recorder.record(url, result, started_at=now, finished_at=now, crawl_job_id=job)
    recorder.record(url, result, started_at=now, finished_at=now)
    assert [kw["crawl_job_id"] for kw in attempts.kw] == [job, None]
