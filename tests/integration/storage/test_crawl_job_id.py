"""V014: crawl_job_id (operator-run grouping above task and attempt) against real Scylla."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from antipiracy_contracts.ids import CorrelationId, CrawlJobId

from crawler2.storage.errors import InvalidRecordError
from crawler2.storage.scylla import ScyllaStorage
from tests.fixtures.contracts import fetch_attempt, url

pytestmark = pytest.mark.integration
T0 = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _target(tag: str) -> object:
    return url(f"/v014/{tag}-{uuid.uuid4().hex[:8]}", host=f"v014-{uuid.uuid4().hex[:6]}.example")


def test_records_of_one_job_correlate_and_other_jobs_stay_distinct(storage: ScyllaStorage) -> None:
    a, b = CrawlJobId.new(), CrawlJobId.new()
    # Two tasks (two correlation ids) in job A, one task in job B.
    a1 = fetch_attempt(_target("a1"), at=T0, seed="j1")  # type: ignore[arg-type]
    a2 = fetch_attempt(_target("a2"), at=T0 + timedelta(minutes=1), seed="j2")  # type: ignore[arg-type]
    b1 = fetch_attempt(_target("b1"), at=T0 + timedelta(minutes=2), seed="j3")  # type: ignore[arg-type]
    storage.fetch_attempts.record(
        a1, correlation_id=CorrelationId.new(), attempt_number=1, crawl_job_id=a
    )
    storage.fetch_attempts.record(
        a2, correlation_id=CorrelationId.new(), attempt_number=1, crawl_job_id=a
    )
    storage.fetch_attempts.record(
        b1, correlation_id=CorrelationId.new(), attempt_number=1, crawl_job_id=b
    )
    rows_a = storage.fetch_attempts.for_crawl_job(a, T0)
    rows_b = storage.fetch_attempts.for_crawl_job(b, T0)
    assert [r.fetch_attempt_id for r in rows_a] == [a2.fetch_attempt_id, a1.fetch_attempt_id]
    assert [r.fetch_attempt_id for r in rows_b] == [b1.fetch_attempt_id]


def test_an_attempt_without_a_job_is_not_indexed_and_a_job_is_never_invented(
    storage: ScyllaStorage,
) -> None:
    job = CrawlJobId.new()
    attempt = fetch_attempt(_target("nojob"), at=T0, seed="n1")  # type: ignore[arg-type]
    storage.fetch_attempts.record(attempt, correlation_id=CorrelationId.new(), attempt_number=1)
    assert storage.fetch_attempts.for_crawl_job(job, T0) == []
    assert storage.fetch_attempts.get(attempt.fetch_attempt_id) == attempt  # legacy path unchanged


def test_replaying_an_attempt_does_not_duplicate_the_job_index_row(storage: ScyllaStorage) -> None:
    job = CrawlJobId.new()
    attempt = fetch_attempt(_target("replay"), at=T0, seed="r1")  # type: ignore[arg-type]
    for _ in range(3):
        storage.fetch_attempts.record(attempt, crawl_job_id=job)
    assert len(storage.fetch_attempts.for_crawl_job(job, T0)) == 1


def test_a_job_partition_is_one_utc_day(storage: ScyllaStorage) -> None:
    job = CrawlJobId.new()
    today = fetch_attempt(_target("d0"), at=T0, seed="d1")  # type: ignore[arg-type]
    next_day = fetch_attempt(_target("d1"), at=T0 + timedelta(days=1), seed="d2")  # type: ignore[arg-type]
    storage.fetch_attempts.record(today, crawl_job_id=job)
    storage.fetch_attempts.record(next_day, crawl_job_id=job)
    assert len(storage.fetch_attempts.for_crawl_job(job, T0)) == 1
    assert len(storage.fetch_attempts.for_crawl_job(job, T0 + timedelta(days=1))) == 1


def test_registry_register_finish_get(storage: ScyllaStorage) -> None:
    job = CrawlJobId.new()
    repo = storage.crawl_jobs
    assert repo.get(job) is None
    repo.register(job, kind="seeds", source="filmhub", label="bounded test", started_at=T0)
    repo.register(
        job, kind="seeds", source="filmhub", label="bounded test", started_at=T0
    )  # idempotent
    got = repo.get(job)
    assert got is not None
    assert (got.kind, got.source, got.label) == (
        "seeds",
        "filmhub",
        "bounded test",
    )
    assert got.finished_at is None  # unknown, never "running"
    repo.finish(job, finished_at=T0 + timedelta(minutes=5))
    done = repo.get(job)
    assert done is not None
    assert done.finished_at == T0 + timedelta(minutes=5)
    repo.register(job, kind="seeds", source="filmhub", label="bounded test", started_at=T0)
    assert repo.get(job).finished_at == T0 + timedelta(minutes=5)  # type: ignore[union-attr]
    assert [j.crawl_job_id for j in repo.get_many([job, CrawlJobId.new()])] == [job]


def test_finish_alone_does_not_fabricate_a_job(storage: ScyllaStorage) -> None:
    ghost = CrawlJobId.new()
    storage.crawl_jobs.finish(ghost, finished_at=T0)
    assert storage.crawl_jobs.get(ghost) is None


@pytest.mark.parametrize(
    ("kind", "source"),
    [
        ("cron", "filmhub"),
        ("seeds", "https://evil.example/?q=1"),
        ("seeds", "x" * 129),
        ("seeds", ""),
    ],
)
def test_registry_rejects_malformed_input(storage: ScyllaStorage, kind: str, source: str) -> None:
    with pytest.raises(InvalidRecordError):
        storage.crawl_jobs.register(
            CrawlJobId.new(), kind=kind, source=source, label=None, started_at=T0
        )
