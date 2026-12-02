"""One seeds/search run = one registered crawl job; only a completed run writes finished_at."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from antipiracy_contracts.ids import CrawlJobId

from crawler2.discovery.cli import _finish_job, _start_job
from crawler2.storage.errors import StorageUnavailableError


class _Jobs:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.registered: list[tuple[CrawlJobId, dict[str, Any]]] = []
        self.finished: list[CrawlJobId] = []

    def register(self, job: CrawlJobId, **kw: Any) -> None:
        if self.fail:
            raise StorageUnavailableError("down")
        self.registered.append((job, kw))

    def finish(self, job: CrawlJobId, *, finished_at: Any) -> None:
        if self.fail:
            raise StorageUnavailableError("down")
        self.finished.append(job)


def _ctx(jobs: _Jobs) -> Any:
    return SimpleNamespace(storage=SimpleNamespace(crawl_jobs=jobs))


def test_each_run_registers_a_distinct_job_with_its_kind_and_source() -> None:
    jobs = _Jobs()
    a = _start_job(_ctx(jobs), "seeds", "src-a", "a.txt")
    b = _start_job(_ctx(jobs), "seeds", "src-a", "a.txt")  # an --every repetition
    assert a != b
    assert [(j, kw["kind"], kw["source"], kw["label"]) for j, kw in jobs.registered] == [
        (a, "seeds", "src-a", "a.txt"),
        (b, "seeds", "src-a", "a.txt"),
    ]
    assert jobs.finished == []  # starting a run never marks it finished


def test_finish_is_written_only_when_the_caller_reaches_it() -> None:
    jobs = _Jobs()
    job = _start_job(_ctx(jobs), "search", "search", "q.txt")
    _finish_job(_ctx(jobs), job)
    assert jobs.finished == [job]


def test_a_registry_outage_never_blocks_the_run_and_the_id_is_still_minted() -> None:
    jobs = _Jobs(fail=True)
    job = _start_job(_ctx(jobs), "seeds", "s", "f.txt")
    assert isinstance(job, CrawlJobId)
    _finish_job(_ctx(jobs), job)  # swallowed, logged
    assert jobs.registered == []
    assert jobs.finished == []
