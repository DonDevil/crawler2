"""The worker's per-job outcome write (``WorkerRuntime._record_job_outcome``) on real Scylla."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from antipiracy_contracts.ids import CrawlJobId
from antipiracy_contracts.models.web import UrlRef

from crawler2.core.configuration import ExecutionQueue, Settings
from crawler2.core.configuration.settings import PoolSettings
from crawler2.core.observability import Metrics
from crawler2.crawlers.runtime import WorkerRuntime
from crawler2.frontier.model import Claim
from crawler2.storage.scylla import ScyllaStorage
from crawler2.storage.scylla.crawl_job_urls import JobUrlState

pytestmark = pytest.mark.integration
T0 = datetime(2026, 12, 2, 12, tzinfo=UTC)
S, F, R = JobUrlState.SUCCEEDED, JobUrlState.FAILED, JobUrlState.RETRYING


def _rt(storage: ScyllaStorage) -> WorkerRuntime:
    return WorkerRuntime(
        frontier=MagicMock(), queue=ExecutionQueue.HTTP, fetcher=MagicMock(),
        recorder=MagicMock(), settings=PoolSettings(concurrency=1), health=MagicMock(),
        metrics=Metrics(Settings()), max_memory_mb=4096, job_urls=storage.crawl_job_urls,
    )  # fmt: skip


def _url() -> UrlRef:
    return UrlRef.of(f"http://rt-{uuid.uuid4().hex[:8]}.example/p")


def _claim(job: CrawlJobId, u: UrlRef, task: str) -> Claim:
    return Claim(
        url_id=u.url_id, url=u.url, domain_id=u.domain_id, queue=ExecutionQueue.HTTP,
        priority=1, attempt=1, token="t", lease_expires_at=0.0, claimed_at=0.0,  # noqa: S106
        task_id=task, crawl_job_id=job,
    )  # fmt: skip


def _assoc(repo, job, u, state, at=T0, **kw):  # type: ignore[no-untyped-def]
    repo.associate(job, url_id=u.url_id, url=u.url, domain_id=u.domain_id, state=state, at=at, **kw)


def _rec(rt: WorkerRuntime, claim: Claim, state: JobUrlState) -> None:
    asyncio.run(rt._record_job_outcome(claim, state))


@pytest.mark.parametrize("state", [S, F, R])
def test_outcome_is_persisted_for_the_owner_job(storage: ScyllaStorage, state: JobUrlState) -> None:
    repo, a, u = storage.crawl_job_urls, CrawlJobId.new(), _url()
    _assoc(repo, a, u, JobUrlState.QUEUED, task_id="t1")
    _rec(_rt(storage), _claim(a, u, "t1"), state)
    row = repo.get(a, u.url_id)
    assert row is not None
    assert (row.state, row.task_id, row.shared_with_job) == (state.value, "t1", None)
    assert row.first_associated_at == T0
    assert row.url == u.url


def test_shared_outcome_goes_to_joined_jobs_and_is_marked(storage: ScyllaStorage) -> None:
    repo, a, b, c, u = (
        storage.crawl_job_urls,
        CrawlJobId.new(),
        CrawlJobId.new(),
        CrawlJobId.new(),
        _url(),
    )
    _assoc(repo, a, u, JobUrlState.QUEUED, task_id="t1")
    _assoc(repo, b, u, JobUrlState.JOINED, at=T0 + timedelta(minutes=1), shared_with_job=a)
    _assoc(repo, c, u, JobUrlState.SKIPPED_RECENT, at=T0 + timedelta(minutes=2))
    _rec(_rt(storage), _claim(a, u, "t1"), F)
    ra, rb, rc = (repo.get(j, u.url_id) for j in (a, b, c))
    assert (ra.state, ra.shared_with_job) == ("failed", None)  # type: ignore[union-attr]
    assert (rb.state, rb.shared_with_job) == ("failed", a)  # type: ignore[union-attr]  # shared
    assert rc.state == "skipped_recent"  # type: ignore[union-attr]  # not on this task: untouched
    assert rb.first_associated_at == T0 + timedelta(minutes=1)  # type: ignore[union-attr]


def test_retrying_does_not_resolve_joined_jobs_until_the_final_outcome(
    storage: ScyllaStorage,
) -> None:
    repo, a, b, u, rt = storage.crawl_job_urls, CrawlJobId.new(), CrawlJobId.new(), _url(), None
    rt = _rt(storage)
    _assoc(repo, a, u, JobUrlState.QUEUED, task_id="t1")
    _assoc(repo, b, u, JobUrlState.JOINED, shared_with_job=a)
    _rec(rt, _claim(a, u, "t1"), R)
    assert repo.get(a, u.url_id).state == "retrying"  # type: ignore[union-attr]
    assert repo.get(b, u.url_id).state == "joined"  # type: ignore[union-attr]
    _rec(rt, _claim(a, u, "t1"), S)
    assert repo.get(a, u.url_id).state == "succeeded"  # type: ignore[union-attr]
    assert repo.get(b, u.url_id).state == "succeeded"  # type: ignore[union-attr]


def test_repeat_is_idempotent_and_keeps_first_sighting(storage: ScyllaStorage) -> None:
    repo, a, b, u, rt = (
        storage.crawl_job_urls,
        CrawlJobId.new(),
        CrawlJobId.new(),
        _url(),
        _rt(storage),
    )
    _assoc(repo, a, u, JobUrlState.QUEUED, task_id="t1")
    _assoc(repo, b, u, JobUrlState.JOINED, shared_with_job=a)
    for _ in range(3):
        _rec(rt, _claim(a, u, "t1"), S)
    assert len(list(repo.urls_for_job(a))) == 1
    assert len(list(repo.urls_for_job(b))) == 1
    assert [j for j, _ in repo.jobs_for_url(u.url_id)].count(a) == 1
    ra, rb = repo.get(a, u.url_id), repo.get(b, u.url_id)
    assert (ra.state, rb.state, ra.first_associated_at) == ("succeeded", "succeeded", T0)  # type: ignore[union-attr]
    assert ra.url == u.url  # type: ignore[union-attr]
    assert ra.url_id == u.url_id  # type: ignore[union-attr]


def test_later_job_gets_its_own_task_after_the_first_completes(storage: ScyllaStorage) -> None:
    repo, a, b, u, rt = (
        storage.crawl_job_urls,
        CrawlJobId.new(),
        CrawlJobId.new(),
        _url(),
        _rt(storage),
    )
    _assoc(repo, a, u, JobUrlState.QUEUED, task_id="t1")
    _rec(rt, _claim(a, u, "t1"), S)
    # b arrives after a's task finished: its own task, not joined
    _assoc(repo, b, u, JobUrlState.QUEUED, at=T0 + timedelta(hours=1), task_id="t2")
    _rec(rt, _claim(b, u, "t2"), F)
    ra, rb = repo.get(a, u.url_id), repo.get(b, u.url_id)
    assert (ra.state, ra.task_id, ra.shared_with_job) == ("succeeded", "t1", None)  # type: ignore[union-attr]
    assert (rb.state, rb.task_id, rb.shared_with_job) == ("failed", "t2", None)  # type: ignore[union-attr]
    assert ra.first_associated_at == T0  # type: ignore[union-attr]
    assert rb.first_associated_at == T0 + timedelta(hours=1)  # type: ignore[union-attr]
    assert {j for j, _ in repo.jobs_for_url(u.url_id)} == {a, b}


def test_missing_association_is_created_rather_than_half_written(storage: ScyllaStorage) -> None:
    repo, a, u = storage.crawl_job_urls, CrawlJobId.new(), _url()
    _rec(_rt(storage), _claim(a, u, "t1"), S)  # the admission-time write was lost
    row = repo.get(a, u.url_id)
    assert row is not None
    assert (row.state, row.url) == ("succeeded", u.url)
    assert [j for j, _ in repo.jobs_for_url(u.url_id)] == [a]  # reverse row exists too


def test_job_less_claim_writes_nothing(storage: ScyllaStorage) -> None:
    repo, u = storage.crawl_job_urls, _url()
    claim = _claim(CrawlJobId.new(), u, "t1")
    object.__setattr__(claim, "crawl_job_id", None)
    _rec(_rt(storage), claim, S)
    assert repo.jobs_for_url(u.url_id) == []
