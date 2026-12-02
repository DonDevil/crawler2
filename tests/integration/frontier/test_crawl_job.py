"""Crawl job id: set once at task creation (first admitting job wins), kept across retries."""

from __future__ import annotations

import pytest
from antipiracy_contracts.ids import CrawlJobId

from crawler2.core.configuration import ExecutionQueue as Q
from crawler2.frontier import Admission
from crawler2.frontier.redis import RedisFrontier
from tests.integration.frontier.conftest import Clock, url

pytestmark = pytest.mark.integration


def test_the_job_is_carried_by_the_claim_and_kept_across_every_retry_path(
    frontier: RedisFrontier, clock: Clock
) -> None:
    job = CrawlJobId.new()
    frontier.admit(Admission(url("j", 1), crawl_job_id=job))
    c1 = frontier.claim(Q.HTTP)
    assert c1 is not None
    assert c1.crawl_job_id == job
    hb = frontier.heartbeat(c1)
    assert hb is not None
    assert hb.crawl_job_id == job
    frontier.fail(c1, "network_error")
    seen = []
    for step in ("defer", "crash"):
        clock.advance(1000)
        c = frontier.claim(Q.HTTP)
        assert c is not None
        seen.append(c.crawl_job_id)
        if step == "defer":
            frontier.defer(c)
        else:
            clock.advance(frontier.lease_ttl_s + 5)
            assert frontier.recover().recovered == 1
    clock.advance(1000)
    last = frontier.claim(Q.HTTP)
    assert last is not None
    assert seen == [job, job]
    assert last.crawl_job_id == job


def test_the_first_admitting_job_keeps_the_task_and_a_duplicate_never_re_tags_it(
    frontier: RedisFrontier,
) -> None:
    a, b = CrawlJobId.new(), CrawlJobId.new()
    frontier.admit(Admission(url("k", 1), crawl_job_id=a))
    frontier.admit(Admission(url("k", 1), crawl_job_id=b))  # same URL found again by job b
    c = frontier.claim(Q.HTTP)
    assert c is not None
    assert c.crawl_job_id == a


def test_tasks_of_different_jobs_are_distinguishable_and_their_correlations_stay_distinct(
    frontier: RedisFrontier,
) -> None:
    a, b = CrawlJobId.new(), CrawlJobId.new()
    frontier.admit(Admission(url("m", 1), crawl_job_id=a))
    frontier.admit(Admission(url("m", 2), crawl_job_id=a))
    frontier.admit(Admission(url("m", 3), crawl_job_id=b))
    claims = [frontier.claim(Q.HTTP) for _ in range(3)]
    assert all(c is not None for c in claims)
    jobs = [c.crawl_job_id for c in claims if c is not None]
    assert sorted(map(str, jobs)) == sorted(map(str, [a, a, b]))
    correlations = {c.correlation_id for c in claims if c is not None}
    assert len(correlations) == 3  # one per task, not per job


def test_a_task_admitted_without_a_job_and_a_legacy_task_claim_with_none(
    frontier: RedisFrontier, redis_conn
) -> None:  # type: ignore[no-untyped-def]
    frontier.admit(Admission(url("n", 1)))
    c = frontier.claim(Q.HTTP)
    assert c is not None
    assert c.crawl_job_id is None
    frontier.complete(c)
    frontier.admit(Admission(url("n", 2), crawl_job_id=CrawlJobId.new()))
    keys = list(redis_conn.scan_iter(f"{frontier._prefix}task:*"))
    assert len(keys) == 1
    redis_conn.hdel(keys[0], "job")  # what a task admitted before this change looks like
    legacy = frontier.claim(Q.HTTP)
    assert legacy is not None
    assert legacy.crawl_job_id is None
