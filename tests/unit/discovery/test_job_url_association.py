"""Many-to-many job-to-URL association at admission: dedup decides tasks, never association."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from antipiracy_contracts.ids import CrawlJobId

from crawler2.discovery.admission import Candidate, Origin, Outcome
from crawler2.frontier.model import AdmitOutcome, AdmitResult
from crawler2.storage.scylla.crawl_job_urls import JobUrlState
from tests.unit.discovery.test_admission import T0, World, ref


class MemoryJobUrls:
    """Mirrors the repository contract: first state sticks except ``queued``; repeats are no-ops."""

    def __init__(self) -> None:
        self.rows: dict[tuple[CrawlJobId, str], dict[str, Any]] = {}
        self.calls = 0

    def associate(self, job: CrawlJobId, **kw: Any) -> bool:
        self.calls += 1
        key = (job, str(kw["url_id"]))
        row = self.rows.get(key)
        if row is None:
            self.rows[key] = {"first": kw["at"], "last": kw["at"], **kw}
            return True
        row["last"] = kw["at"]
        if kw["state"] is JobUrlState.QUEUED:
            row["state"] = JobUrlState.QUEUED
        return False


def _world() -> tuple[World, MemoryJobUrls]:
    w = World()
    sink = MemoryJobUrls()
    w.admitter._job_urls = sink
    return w, sink


def _cand(url: str) -> Candidate:
    return Candidate(ref(url), Origin.LINK, source_url="http://site.test/")


def _state(sink: MemoryJobUrls, job: CrawlJobId, url: str) -> JobUrlState:
    return sink.rows[(job, str(ref(url).url_id))]["state"]


def test_the_same_url_in_two_jobs_is_associated_with_both_and_the_second_joins() -> None:
    w, sink = _world()
    a, b = CrawlJobId.new(), CrawlJobId.new()
    url = "http://site.test/film"
    w.admitter.admit([_cand(url)], crawl_job_id=a)
    w.admitter.admit([_cand(url)], crawl_job_id=b)
    assert _state(sink, a, url) is JobUrlState.QUEUED
    assert _state(sink, b, url) is JobUrlState.SKIPPED_RECENT  # inside the revisit window
    assert len(w.frontier.admitted) == 1  # one task; the association is separate from it
    assert {k[0] for k in sink.rows} == {a, b}


def test_a_duplicate_against_another_jobs_active_task_is_joined_with_the_owner() -> None:
    w, sink = _world()
    a, b = CrawlJobId.new(), CrawlJobId.new()
    url = "http://site.test/film"
    w.admitter.admit([_cand(url)], crawl_job_id=a)
    w.now += timedelta(days=30)  # past revisit: the frontier, not the gate, now dedupes
    original = w.frontier.admit_many
    w.frontier.admit_many = lambda adms: (
        [  # type: ignore[method-assign]
            AdmitResult(AdmitOutcome.DUPLICATE, "ready", a) for _ in original([])
        ]
        or [AdmitResult(AdmitOutcome.DUPLICATE, "ready", a) for _ in adms]
    )
    out = w.admitter.admit([_cand(url)], crawl_job_id=b)
    assert out[ref(url).url_id] is Outcome.MERGED
    row = sink.rows[(b, str(ref(url).url_id))]
    assert row["state"] is JobUrlState.JOINED
    assert row["shared_with_job"] == a


def test_repeated_discovery_in_one_job_is_one_association_and_one_task() -> None:
    w, sink = _world()
    a = CrawlJobId.new()
    url = "http://site.test/film"
    for _ in range(3):
        w.admitter.admit([_cand(url), _cand(url)], crawl_job_id=a)
        w.now += timedelta(seconds=1)
    assert len([k for k in sink.rows if k[0] == a]) == 1
    assert len(w.frontier.admitted) == 1
    assert sink.rows[(a, str(ref(url).url_id))]["first"] == T0  # first sighting kept


def test_blocked_and_untagged_candidates() -> None:
    w, sink = _world()
    a = CrawlJobId.new()
    w.admitter.admit([_cand("http://ads.test/x")], crawl_job_id=a)
    assert _state(sink, a, "http://ads.test/x") is JobUrlState.BLOCKED
    before = sink.calls
    w.admitter.admit([_cand("http://site.test/y")])  # no job: nothing associated
    assert sink.calls == before


def test_rejected_full_is_recorded_for_the_job_without_a_task() -> None:
    w = World(full=True)
    sink = MemoryJobUrls()
    w.admitter._job_urls = sink
    a = CrawlJobId.new()
    w.admitter.admit([_cand("http://site.test/z")], crawl_job_id=a)
    assert _state(sink, a, "http://site.test/z") is JobUrlState.REJECTED_FULL
    assert w.frontier.admitted == []
