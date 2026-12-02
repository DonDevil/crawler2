"""``WorkerRuntime._record_job_outcome``: which writes it makes, and that it never raises."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from antipiracy_contracts.ids import CrawlJobId
from antipiracy_contracts.models.web import UrlRef

from crawler2.core.configuration import ExecutionQueue, Settings
from crawler2.core.configuration.settings import PoolSettings
from crawler2.core.observability import Metrics
from crawler2.crawlers.runtime import WorkerRuntime
from crawler2.frontier.model import Claim
from crawler2.storage.errors import StorageUnavailableError
from crawler2.storage.scylla.crawl_job_urls import JobUrlState


class Sink:
    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[tuple[str, CrawlJobId, dict]] = []
        self.fail_on = fail_on

    def record_outcome(self, job, **kw):  # type: ignore[no-untyped-def]
        self.calls.append(("record_outcome", job, kw))
        if self.fail_on == "record_outcome":
            raise StorageUnavailableError("scylla down")

    def resolve_joined(self, owner, **kw):  # type: ignore[no-untyped-def]
        self.calls.append(("resolve_joined", owner, kw))
        if self.fail_on == "resolve_joined":
            raise StorageUnavailableError("scylla down")
        return 0


def _rt(sink: Sink | None) -> WorkerRuntime:
    return WorkerRuntime(
        frontier=MagicMock(),
        queue=ExecutionQueue.HTTP,
        fetcher=MagicMock(),
        recorder=MagicMock(),
        settings=PoolSettings(concurrency=1),
        health=MagicMock(),
        metrics=Metrics(Settings()),
        max_memory_mb=4096,
        job_urls=sink,
    )


def _claim(job: CrawlJobId | None, url: str = "http://a.example/x") -> Claim:
    ref = UrlRef.of(url)
    return Claim(
        url_id=ref.url_id, url=ref.url, domain_id=ref.domain_id, queue=ExecutionQueue.HTTP,
        priority=1, attempt=1, token="t", lease_expires_at=0.0, claimed_at=0.0,  # noqa: S106
        task_id=str(ref.url_id), crawl_job_id=job,
    )  # fmt: skip


def _run(rt: WorkerRuntime, claim: Claim, state: JobUrlState) -> None:
    asyncio.run(rt._record_job_outcome(claim, state))


@pytest.mark.parametrize("state", [JobUrlState.SUCCEEDED, JobUrlState.FAILED])
def test_final_outcome_is_recorded_then_shared_with_joined_jobs(state: JobUrlState) -> None:
    sink, job = Sink(), CrawlJobId.new()
    claim = _claim(job)
    _run(_rt(sink), claim, state)
    assert [c[0] for c in sink.calls] == ["record_outcome", "resolve_joined"]
    _, owner, kw = sink.calls[0]
    assert owner == job
    assert (kw["url_id"], kw["url"], kw["state"], kw["task_id"]) == (
        claim.url_id, claim.url, state, claim.key,
    )  # fmt: skip
    assert kw["domain_id"] == UrlRef.of(claim.url).domain_id
    _, owner2, kw2 = sink.calls[1]
    assert (owner2, kw2["url_id"], kw2["state"]) == (job, claim.url_id, state)
    assert kw2["at"] == kw["at"]  # one timestamp for the owner and the joined jobs


def test_retrying_is_owner_only_joined_jobs_wait_for_the_final_outcome() -> None:
    sink = Sink()
    _run(_rt(sink), _claim(CrawlJobId.new()), JobUrlState.RETRYING)
    assert [c[0] for c in sink.calls] == ["record_outcome"]
    assert sink.calls[0][2]["state"] is JobUrlState.RETRYING


def test_no_job_or_no_sink_writes_nothing() -> None:
    sink = Sink()
    _run(_rt(sink), _claim(None), JobUrlState.SUCCEEDED)
    assert sink.calls == []
    _run(_rt(None), _claim(CrawlJobId.new()), JobUrlState.SUCCEEDED)  # must not raise


@pytest.mark.parametrize("fail_on", ["record_outcome", "resolve_joined"])
def test_storage_failure_is_swallowed_and_does_not_continue_past_the_failed_write(
    fail_on: str,
) -> None:
    sink = Sink(fail_on=fail_on)
    _run(_rt(sink), _claim(CrawlJobId.new()), JobUrlState.FAILED)  # no exception
    names = [c[0] for c in sink.calls]
    assert names == (
        ["record_outcome"] if fail_on == "record_outcome" else ["record_outcome", "resolve_joined"]
    )


def test_a_repeat_call_sends_the_same_identity_each_time() -> None:
    sink, job = Sink(), CrawlJobId.new()
    claim, rt = _claim(job), _rt(sink)
    for _ in range(3):
        _run(rt, claim, JobUrlState.SUCCEEDED)
    keys = {
        (c[1], c[2]["url_id"], c[2]["state"], c[2]["task_id"])
        for c in sink.calls
        if c[0] == "record_outcome"
    }
    assert len(keys) == 1
