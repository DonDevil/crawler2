"""Frontier + job association: global dedup stays, a later job can re-crawl a finished URL."""

from __future__ import annotations

import pytest
from antipiracy_contracts.ids import CrawlJobId

from crawler2.core.configuration import ExecutionQueue as Q
from crawler2.frontier import Admission
from crawler2.frontier.model import AdmitOutcome, CompleteOutcome
from crawler2.frontier.redis import RedisFrontier
from tests.integration.frontier.conftest import url

pytestmark = pytest.mark.integration


def test_a_duplicate_reports_the_owning_job_so_the_second_job_can_be_associated(
    frontier: RedisFrontier,
) -> None:
    a, b = CrawlJobId.new(), CrawlJobId.new()
    assert frontier.admit(Admission(url("rc", 1), crawl_job_id=a)).outcome is AdmitOutcome.READY
    dup = frontier.admit(Admission(url("rc", 1), crawl_job_id=b))
    assert dup.outcome is AdmitOutcome.DUPLICATE
    assert dup.existing_job == a  # the task keeps its owner; the association is stored elsewhere
    same = frontier.admit(Admission(url("rc", 1), crawl_job_id=a))
    assert (same.outcome, same.existing_job) == (AdmitOutcome.DUPLICATE, a)  # no second task


def test_once_the_task_finished_the_next_job_gets_its_own_task_and_claim_carries_it(
    frontier: RedisFrontier,
) -> None:
    a, b = CrawlJobId.new(), CrawlJobId.new()
    frontier.admit(Admission(url("rd", 1), crawl_job_id=a))
    c1 = frontier.claim(Q.HTTP)
    assert c1 is not None
    assert c1.crawl_job_id == a
    assert frontier.complete(c1) is CompleteOutcome.COMPLETED
    again = frontier.admit(Admission(url("rd", 1), crawl_job_id=b))
    assert again.outcome is AdmitOutcome.READY  # the global URL identity is unchanged: same url_id
    c2 = frontier.claim(Q.HTTP)
    assert c2 is not None
    assert (c2.url_id, c2.crawl_job_id) == (c1.url_id, b)


def test_an_untagged_task_reports_no_owner(frontier: RedisFrontier) -> None:
    frontier.admit(Admission(url("re", 1)))
    dup = frontier.admit(Admission(url("re", 1), crawl_job_id=CrawlJobId.new()))
    assert dup.existing_job is None
