"""Durable review candidates (V011, R1/R2) against real Scylla."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from crawler2.storage.errors import InvalidRecordError, StorageUnavailableError
from crawler2.storage.layout import REVIEW_CANDIDATE_SHARDS
from crawler2.storage.scylla import ScyllaStorage
from crawler2.storage.scylla.review_candidates import (
    ReviewCandidate,
    ScyllaReviewCandidateRepository,
    shard_for,
)

pytestmark = pytest.mark.integration
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def host() -> str:
    return f"h{uuid.uuid4().hex[:8]}.example"


def _cand(host: str, n: int = 1, **kw: Any) -> ReviewCandidate:
    base = ReviewCandidate(
        link_id=f"{host}#{n}",
        origin_page_url=f"https://{host}/watch/{n}",
        candidate_url=f"https://mirror.example/get/{n}",
        origin_domain=host,
        candidate_domain="mirror.example",
        strict_mode="external_strict",
        classification_confidence=0.4,
        classification_reasons=("external_nofollow", "download_evidence"),
        anchor_text="Download",
        page_observation_id=uuid.uuid4(),
        page_version_id=uuid.uuid4(),
        correlation_id="corr-1",
        causation_id="cause-1",
    )
    return replace(base, **kw)


def test_record_reads_back_every_field(storage: ScyllaStorage, host: str) -> None:
    repo = storage.review_candidates
    cand = _cand(host)
    repo.record(cand, observed_at=T0)
    row = repo.get(host, cand.candidate_id)
    assert row is not None
    assert row.link_kind == "review_candidate"
    assert (row.link_id, row.candidate_url, row.origin_page_url) == (
        cand.link_id,
        cand.candidate_url,
        cand.origin_page_url,
    )
    assert (row.origin_domain, row.candidate_domain) == (host, "mirror.example")
    assert row.strict_mode == "external_strict"
    assert row.classification_confidence == 0.4
    assert row.classification_reasons == ("external_nofollow", "download_evidence")
    assert row.anchor_text == "Download"
    assert row.page_observation_id == cand.page_observation_id
    assert row.page_version_id == cand.page_version_id
    assert (row.correlation_id, row.causation_id) == ("corr-1", "cause-1")
    assert row.review_status == "new"
    assert row.first_seen == T0
    assert row.last_seen == T0
    assert row.source_url_id is not None


def test_replay_is_idempotent(storage: ScyllaStorage, host: str) -> None:
    repo = storage.review_candidates
    cand = _cand(host)
    for _ in range(3):
        repo.record(cand, observed_at=T0)
    assert len(repo.by_domain(host)) == 1
    assert len(repo.sightings(cand.candidate_id)) == 1


def test_first_seen_and_last_seen_converge_under_out_of_order_delivery(
    storage: ScyllaStorage, host: str
) -> None:
    repo = storage.review_candidates
    cand = _cand(host)
    t1, t2, t3 = T0, T0 + timedelta(hours=1), T0 + timedelta(hours=2)
    for at in (t2, t3, t1, t2):  # newest-but-one, newest, oldest, a duplicate
        repo.record(replace(cand, correlation_id=f"c-{at.hour}"), observed_at=at)
    row = repo.get(host, cand.candidate_id)
    assert row is not None
    assert row.first_seen == t1
    assert row.last_seen == t3
    assert row.correlation_id == f"c-{t3.hour}"  # latest sighting describes the state
    seen = [s.seen_at for s in repo.sightings(cand.candidate_id)]
    assert seen == [t3, t2, t1]  # newest first, the duplicate did not add a row


def test_recrawl_does_not_reset_a_reviewer_decision(storage: ScyllaStorage, host: str) -> None:
    repo = storage.review_candidates
    cand = _cand(host)
    repo.record(cand, observed_at=T0)
    shard = shard_for(cand.candidate_id)
    storage.session.execute_raw(
        f"UPDATE {storage.session.keyspace}.review_candidates SET review_status = 'rejected' "
        f"WHERE origin_domain = '{host}' AND shard = {shard} AND candidate_id = {cand.candidate_id}"
    )
    repo.record(cand, observed_at=T0 + timedelta(days=1))
    row = repo.get(host, cand.candidate_id)
    assert row is not None
    assert row.review_status == "rejected"
    assert row.last_seen == T0 + timedelta(days=1)


def test_distinct_leads_are_listed_across_shards_newest_first(
    storage: ScyllaStorage, host: str
) -> None:
    repo = storage.review_candidates
    n = 40
    for i in range(n):
        repo.record(_cand(host, i), observed_at=T0 + timedelta(minutes=i))
    rows = repo.by_domain(host, limit=100)
    assert len(rows) == n
    stamps = [r.last_seen for r in rows if r.last_seen is not None]
    assert len(stamps) == n
    assert stamps == sorted(stamps, reverse=True)
    assert len({shard_for(r.candidate_id) for r in rows}) > 1  # genuinely spread over shards
    assert repo.by_domain(host, limit=5) == rows[:5]
    assert repo.by_domain("other-" + host) == []


def test_sightings_keep_distinct_correlations_at_one_instant(
    storage: ScyllaStorage, host: str
) -> None:
    repo = storage.review_candidates
    cand = _cand(host)
    repo.record(replace(cand, correlation_id="a"), observed_at=T0)
    repo.record(replace(cand, correlation_id="b"), observed_at=T0)
    repo.record(replace(cand, correlation_id=None), observed_at=T0)
    assert {s.correlation_id for s in repo.sightings(cand.candidate_id)} == {"a", "b", None}


def test_sighting_table_carries_the_180_day_retention(storage: ScyllaStorage) -> None:
    ks = storage.session.keyspace
    rows = storage.session.execute_raw(
        "SELECT default_time_to_live FROM system_schema.tables "
        f"WHERE keyspace_name = '{ks}' AND table_name = 'review_candidate_sightings'"
    )
    assert rows[0].default_time_to_live == 15552000


def test_candidate_without_correlation_or_page_ids_is_valid(
    storage: ScyllaStorage, host: str
) -> None:
    repo = storage.review_candidates
    cand = _cand(host, page_observation_id=None, page_version_id=None, correlation_id=None,
                 causation_id=None, anchor_text=None)  # fmt: skip
    repo.record(cand, observed_at=T0)
    row = repo.get(host, cand.candidate_id)
    assert row is not None
    assert row.correlation_id is None
    assert row.page_version_id is None
    assert row.anchor_text is None


def test_anchor_text_is_truncated_not_rejected(storage: ScyllaStorage, host: str) -> None:
    repo = storage.review_candidates
    cand = _cand(host, anchor_text="x" * 5000)
    repo.record(cand, observed_at=T0)
    row = repo.get(host, cand.candidate_id)
    assert row is not None
    assert row.anchor_text is not None
    assert len(row.anchor_text) == 512


def test_invalid_records_write_nothing(storage: ScyllaStorage, host: str) -> None:
    repo = storage.review_candidates
    bad = _cand(host, classification_confidence=float("nan"))
    with pytest.raises(InvalidRecordError):
        repo.record(bad, observed_at=T0)
    with pytest.raises(InvalidRecordError):
        repo.record(_cand(host, 2, classification_confidence=0.9), observed_at=T0)
    assert repo.by_domain(host) == []
    assert repo.sightings(bad.candidate_id) == []


def test_store_unavailable_is_raised_not_swallowed(storage: ScyllaStorage, host: str) -> None:
    class Down:
        def bind(self, *args: Any) -> Any:
            return storage.session.bind(*args)

        def logged_batch(self, *args: Any) -> Any:
            return storage.session.logged_batch(*args)

        def execute(self, *_: Any) -> Any:
            raise StorageUnavailableError("down")

    repo = ScyllaReviewCandidateRepository(Down())  # type: ignore[arg-type]
    with pytest.raises(StorageUnavailableError):
        repo.record(_cand(host), observed_at=T0)


def test_shard_count_matches_the_migration_comment() -> None:
    assert REVIEW_CANDIDATE_SHARDS == 16
