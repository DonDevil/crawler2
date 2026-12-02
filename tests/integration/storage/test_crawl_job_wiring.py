"""crawl_job_id end to end on real Scylla: the recorder writes the job, the job index lists it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from antipiracy_contracts.ids import CorrelationId, CrawlJobId
from antipiracy_contracts.models.web import FetchCapability, UrlRef

from crawler2.crawlers.model import FetchResult, Outcome
from crawler2.crawlers.recorder import StorageRecorder
from crawler2.storage.scylla import ScyllaStorage

pytestmark = pytest.mark.integration


def _failed(url: UrlRef) -> FetchResult:
    return FetchResult(
        outcome=Outcome.NETWORK_ERROR,
        capability=FetchCapability.HTTP,
        requested_url=url.url,
        final_url=None,
        status=None,
        content_type=None,
        body=None,
    )


def test_the_recorder_persists_the_job_and_jobs_stay_distinguishable(
    storage: ScyllaStorage,
) -> None:
    recorder = StorageRecorder(
        storage.fetch_attempts,
        None,  # type: ignore[arg-type]  # a failed fetch records no page
        None,  # type: ignore[arg-type]
        worker="dev-1:http:1:" + "0" * 32,
    )
    host = f"wiring-{uuid.uuid4().hex[:8]}.example"
    a, b = CrawlJobId.new(), CrawlJobId.new()
    now = datetime.now(UTC)
    ua, ub, un = (UrlRef.of(f"http://{host}/{n}") for n in ("a", "b", "none"))
    storage.crawl_jobs.register(a, kind="seeds", source="wiring", label=None, started_at=now)
    storage.crawl_jobs.register(b, kind="seeds", source="wiring", label=None, started_at=now)
    for url, job in ((ua, a), (ub, b), (un, None)):
        recorder.record(
            url,
            _failed(url),
            started_at=now,
            finished_at=now,
            correlation_id=CorrelationId.new(),
            attempt_number=1,
            crawl_job_id=job,
        )
    in_a = {r.url_id for r in storage.fetch_attempts.for_crawl_job(a, now)}
    in_b = {r.url_id for r in storage.fetch_attempts.for_crawl_job(b, now)}
    assert in_a == {ua.url_id}
    assert in_b == {ub.url_id}
    assert un.url_id not in in_a | in_b  # a task without a job is never indexed under one
    job_a = storage.crawl_jobs.get(a)
    assert job_a is not None
    assert (job_a.kind, job_a.source, job_a.finished_at) == ("seeds", "wiring", None)
