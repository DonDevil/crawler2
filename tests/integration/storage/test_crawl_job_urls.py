"""Job-to-URL many-to-many on real Scylla: idempotent association, independent per-job state."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from antipiracy_contracts.ids import CrawlJobId
from antipiracy_contracts.models.web import UrlRef

from crawler2.storage.errors import InvalidRecordError
from crawler2.storage.scylla import ScyllaStorage
from crawler2.storage.scylla.crawl_job_urls import BUCKETS, JobUrlState, bucket_of

pytestmark = pytest.mark.integration
T0 = datetime(2026, 12, 2, 12, tzinfo=UTC)


def _url(tag: str = "") -> UrlRef:
    return UrlRef.of(f"http://jobs-{uuid.uuid4().hex[:8]}.example/{tag}")


def _assoc(repo, job, u, state=JobUrlState.QUEUED, at=T0, **kw):  # type: ignore[no-untyped-def]
    return repo.associate(
        job, url_id=u.url_id, url=u.url, domain_id=u.domain_id, state=state, at=at, **kw
    )


def test_one_url_in_two_jobs_and_one_job_with_many_urls(storage: ScyllaStorage) -> None:
    repo = storage.crawl_job_urls
    a, b = CrawlJobId.new(), CrawlJobId.new()
    u1, u2 = _url("1"), _url("2")
    assert _assoc(repo, a, u1)
    assert _assoc(repo, a, u2)
    assert _assoc(repo, b, u1)
    assert {j for j, _ in repo.jobs_for_url(u1.url_id)} == {a, b}
    assert {j for j, _ in repo.jobs_for_url(u2.url_id)} == {a}
    assert {r.url_id for r in repo.urls_for_job(a)} == {u1.url_id, u2.url_id}
    assert {r.url_id for r in repo.urls_for_job(b)} == {u1.url_id}


def test_repeat_association_is_idempotent_and_keeps_the_first_sighting(
    storage: ScyllaStorage,
) -> None:
    repo = storage.crawl_job_urls
    a, u = CrawlJobId.new(), _url()
    assert _assoc(repo, a, u, at=T0) is True
    for i in range(1, 4):
        assert _assoc(repo, a, u, JobUrlState.SKIPPED_RECENT, at=T0 + timedelta(hours=i)) is False
    row = repo.get(a, u.url_id)
    assert row is not None
    assert row.first_associated_at == T0
    assert row.last_associated_at == T0 + timedelta(hours=3)
    assert row.state == "queued"  # a later 'skipped_recent' sighting never rewrites the state
    assert len(list(repo.urls_for_job(a))) == 1
    assert [t for _, t in repo.jobs_for_url(u.url_id)] == [T0]  # reverse row unchanged


def test_job_states_are_independent_and_recrawl_requeues_only_its_own_job(
    storage: ScyllaStorage,
) -> None:
    repo = storage.crawl_job_urls
    a, b, u = CrawlJobId.new(), CrawlJobId.new(), _url()
    _assoc(repo, a, u, task_id="t")
    _assoc(repo, b, u, JobUrlState.SKIPPED_RECENT)
    repo.record_outcome(
        a, url_id=u.url_id, url=u.url, domain_id=u.domain_id, state=JobUrlState.FAILED,
        at=T0 + timedelta(minutes=1), task_id="t",
    )  # fmt: skip
    ra, rb = repo.get(a, u.url_id), repo.get(b, u.url_id)
    assert (ra.state, rb.state) == ("failed", "skipped_recent")  # type: ignore[union-attr]
    # job a re-crawls the URL later: back to queued, then succeeds; job b is untouched
    _assoc(repo, a, u, JobUrlState.QUEUED, at=T0 + timedelta(days=1), task_id="t2")
    assert repo.get(a, u.url_id).state == "queued"  # type: ignore[union-attr]
    repo.record_outcome(
        a, url_id=u.url_id, url=u.url, domain_id=u.domain_id, state=JobUrlState.SUCCEEDED,
        at=T0 + timedelta(days=1, minutes=1), task_id="t2",
    )  # fmt: skip
    assert repo.get(a, u.url_id).state == "succeeded"  # type: ignore[union-attr]
    assert repo.get(b, u.url_id).state == "skipped_recent"  # type: ignore[union-attr]
    assert repo.get(a, u.url_id).first_associated_at == T0  # type: ignore[union-attr]


def test_a_joined_job_takes_the_owners_outcome_and_remembers_it_was_shared(
    storage: ScyllaStorage,
) -> None:
    repo = storage.crawl_job_urls
    a, b, c, u = CrawlJobId.new(), CrawlJobId.new(), CrawlJobId.new(), _url()
    _assoc(repo, a, u)
    _assoc(repo, b, u, JobUrlState.JOINED, shared_with_job=a)
    _assoc(repo, c, u, JobUrlState.SKIPPED_RECENT)
    n = repo.resolve_joined(a, url_id=u.url_id, state=JobUrlState.SUCCEEDED, at=T0)
    assert n == 1
    rb, rc = repo.get(b, u.url_id), repo.get(c, u.url_id)
    assert (rb.state, rb.shared_with_job) == ("succeeded", a)  # type: ignore[union-attr]
    assert rc.state == "skipped_recent"  # type: ignore[union-attr]
    assert repo.resolve_joined(a, url_id=u.url_id, state=JobUrlState.FAILED, at=T0) == 0


def test_an_outcome_without_a_prior_association_creates_a_whole_row(
    storage: ScyllaStorage,
) -> None:
    repo = storage.crawl_job_urls
    a, u = CrawlJobId.new(), _url()
    repo.record_outcome(
        a, url_id=u.url_id, url=u.url, domain_id=u.domain_id, state=JobUrlState.SUCCEEDED,
        at=T0, task_id="t",
    )  # fmt: skip
    row = repo.get(a, u.url_id)
    assert row is not None
    assert (row.state, row.url, row.first_associated_at) == ("succeeded", u.url, T0)
    assert [j for j, _ in repo.jobs_for_url(u.url_id)] == [a]


def test_state_kinds_are_validated_and_urls_spread_over_buckets(storage: ScyllaStorage) -> None:
    repo = storage.crawl_job_urls
    a, u = CrawlJobId.new(), _url()
    with pytest.raises(InvalidRecordError):
        _assoc(repo, a, u, JobUrlState.SUCCEEDED)
    with pytest.raises(InvalidRecordError):
        repo.record_outcome(
            a, url_id=u.url_id, url=u.url, domain_id=u.domain_id, state=JobUrlState.JOINED,
            at=T0, task_id=None,
        )  # fmt: skip
    assert {bucket_of(_url(str(i)).url_id) for i in range(200)} <= set(range(BUCKETS))
    assert len({bucket_of(_url(str(i)).url_id) for i in range(200)}) > 8
    assert len(list(repo.urls_for_job(a))) == 0
