"""V012: task-level correlation and attempt identity against real Scylla."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from antipiracy_contracts.ids import CorrelationId
from cassandra import InvalidRequest

from crawler2.core.configuration import Settings
from crawler2.storage.errors import InvalidRecordError
from crawler2.storage.scylla import Migrator, ScyllaSession, ScyllaStorage
from crawler2.storage.scylla.review_candidates import ReviewCandidate
from tests.fixtures.contracts import fetch_attempt, url

pytestmark = pytest.mark.integration
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _target(tag: str) -> object:
    return url(f"/v012/{tag}-{uuid.uuid4().hex[:8]}", host=f"v012-{uuid.uuid4().hex[:6]}.example")


def test_attempts_of_one_task_are_listed_newest_first(storage: ScyllaStorage) -> None:
    target = _target("task")
    corr = CorrelationId.new()
    first = fetch_attempt(target, at=T0, seed="a1")  # type: ignore[arg-type]
    second = fetch_attempt(target, at=T0 + timedelta(minutes=5), seed="a2")  # type: ignore[arg-type]
    third = fetch_attempt(target, at=T0 + timedelta(minutes=9), seed="a3")  # type: ignore[arg-type]
    for number, attempt in enumerate(
        (second, first, third), start=1
    ):  # arrival order != time order
        storage.fetch_attempts.record(attempt, correlation_id=corr, attempt_number=number)
    rows = storage.fetch_attempts.for_correlation(corr)
    assert [r.fetch_attempt_id for r in rows] == [
        third.fetch_attempt_id,
        second.fetch_attempt_id,
        first.fetch_attempt_id,
    ]
    assert {r.attempt_number for r in rows} == {1, 2, 3}
    assert all(r.url_id == first.requested.url_id for r in rows)
    assert rows[0].finished_at > rows[0].started_at


def test_replaying_an_attempt_does_not_duplicate_the_index_row(storage: ScyllaStorage) -> None:
    attempt = fetch_attempt(_target("replay"), at=T0, seed="r1")  # type: ignore[arg-type]
    corr = CorrelationId.new()
    for _ in range(3):
        storage.fetch_attempts.record(attempt, correlation_id=corr, attempt_number=1)
    assert len(storage.fetch_attempts.for_correlation(corr)) == 1


def test_attempts_of_different_tasks_do_not_mix(storage: ScyllaStorage) -> None:
    a, b = CorrelationId.new(), CorrelationId.new()
    storage.fetch_attempts.record(fetch_attempt(_target("x"), at=T0, seed="m1"), correlation_id=a)  # type: ignore[arg-type]
    storage.fetch_attempts.record(fetch_attempt(_target("y"), at=T0, seed="m2"), correlation_id=b)  # type: ignore[arg-type]
    assert len(storage.fetch_attempts.for_correlation(a)) == 1
    assert len(storage.fetch_attempts.for_correlation(b)) == 1


def test_an_attempt_without_a_correlation_is_stored_as_before_and_not_indexed(
    storage: ScyllaStorage,
) -> None:
    attempt = fetch_attempt(_target("legacy"), at=T0, seed="l1")  # type: ignore[arg-type]
    storage.fetch_attempts.record(attempt)
    assert storage.fetch_attempts.get(attempt.fetch_attempt_id) == attempt
    row = storage.session.execute_raw(
        f"SELECT correlation_id, attempt_number FROM {storage.session.keyspace}.fetch_attempts "
        f"WHERE fetch_attempt_id = {attempt.fetch_attempt_id.uuid}"
    )[0]
    assert row.correlation_id is None
    assert row.attempt_number is None


def test_the_authoritative_row_carries_the_correlation(storage: ScyllaStorage) -> None:
    attempt = fetch_attempt(_target("auth"), at=T0, seed="u1")  # type: ignore[arg-type]
    corr = CorrelationId.new()
    storage.fetch_attempts.record(attempt, correlation_id=corr, attempt_number=2)
    row = storage.session.execute_raw(
        f"SELECT correlation_id, attempt_number FROM {storage.session.keyspace}.fetch_attempts "
        f"WHERE fetch_attempt_id = {attempt.fetch_attempt_id.uuid}"
    )[0]
    assert row.correlation_id == corr.uuid
    assert row.attempt_number == 2


def test_attempt_number_must_be_positive(storage: ScyllaStorage) -> None:
    attempt = fetch_attempt(_target("bad"), at=T0, seed="b1")  # type: ignore[arg-type]
    with pytest.raises(InvalidRecordError):
        storage.fetch_attempts.record(attempt, correlation_id=CorrelationId.new(), attempt_number=0)


def test_the_correlation_index_has_the_30_day_retention(storage: ScyllaStorage) -> None:
    ks = storage.session.keyspace
    row = storage.session.execute_raw(
        "SELECT default_time_to_live FROM system_schema.tables "
        f"WHERE keyspace_name = '{ks}' AND table_name = 'attempts_by_correlation'"
    )[0]
    assert row.default_time_to_live == 2_592_000


def test_review_candidate_sightings_keep_each_attempt_of_one_task(storage: ScyllaStorage) -> None:
    host = f"v012-{uuid.uuid4().hex[:8]}.example"
    corr = str(CorrelationId.new())
    base = ReviewCandidate(
        link_id=f"{host}#1",
        origin_page_url=f"https://{host}/w/1",
        candidate_url="https://mirror.example/g",
        origin_domain=host,
        candidate_domain="mirror.example",
        strict_mode="external_strict",
        classification_confidence=0.4,
        classification_reasons=("external_nofollow",),
        correlation_id=corr,
    )
    first_attempt, second_attempt = uuid.uuid4(), uuid.uuid4()
    repo = storage.review_candidates
    repo.record(replace(base, attempt_id=first_attempt, attempt_number=1), observed_at=T0)
    repo.record(
        replace(base, attempt_id=second_attempt, attempt_number=2),
        observed_at=T0 + timedelta(hours=1),
    )
    state = repo.get(host, base.candidate_id)
    assert state is not None
    assert state.attempt_id == second_attempt  # the state row describes the latest sighting
    assert state.attempt_number == 2
    assert state.correlation_id == corr
    sightings = repo.sightings(base.candidate_id)
    assert [s.attempt_id for s in sightings] == [second_attempt, first_attempt]
    assert {s.correlation_id for s in sightings} == {corr}  # one task, two attempts
    with pytest.raises(InvalidRecordError):
        repo.record(replace(base, attempt_number=0), observed_at=T0)


def test_a_review_candidate_without_attempt_identity_reads_back_null(
    storage: ScyllaStorage,
) -> None:
    host = f"v012-{uuid.uuid4().hex[:8]}.example"
    cand = ReviewCandidate(
        link_id=f"{host}#1",
        origin_page_url=f"https://{host}/w/1",
        candidate_url="https://mirror.example/g",
        origin_domain=host,
        candidate_domain="mirror.example",
        strict_mode="external_strict",
        classification_confidence=0.4,
        classification_reasons=("external_nofollow",),
    )
    storage.review_candidates.record(cand, observed_at=T0)
    row = storage.review_candidates.get(host, cand.candidate_id)
    assert row is not None
    assert row.attempt_id is None
    assert row.attempt_number is None


def test_the_v011_text_correlation_joins_to_the_uuid_index(storage: ScyllaStorage) -> None:
    from crawler2.storage.correlation import correlation_uuid

    corr = CorrelationId.new()
    attempt = fetch_attempt(_target("join"), at=T0, seed="j1")  # type: ignore[arg-type]
    storage.fetch_attempts.record(attempt, correlation_id=corr, attempt_number=1)
    stored_text = str(corr)  # what V011's text column holds
    assert stored_text.startswith("cor_")
    assert correlation_uuid(stored_text) == corr.uuid
    rows = storage.session.execute_raw(
        f"SELECT fetch_attempt_id FROM {storage.session.keyspace}.attempts_by_correlation "
        f"WHERE correlation_id = {correlation_uuid(stored_text)}"
    )
    assert [r.fetch_attempt_id for r in rows] == [attempt.fetch_attempt_id.uuid]


def test_navigation_link_row_carries_the_correlation(storage: ScyllaStorage) -> None:
    from tests.integration.storage.test_navigation import NOW, _record

    host = f"v012-{uuid.uuid4().hex[:8]}.example"
    corr = CorrelationId.new()
    storage.navigation.record(_record(host, f"{host}#c"), recorded_at=NOW, correlation_id=corr)
    storage.navigation.record(_record(host, f"{host}#n"), recorded_at=NOW)
    with_corr = storage.navigation.latest(f"{host}#c")
    without = storage.navigation.latest(f"{host}#n")
    assert with_corr is not None
    assert with_corr.correlation_id == str(corr.uuid)
    assert without is not None
    assert without.correlation_id is None


def test_a_half_applied_v012_can_be_rerun(settings: Settings) -> None:
    """Simulate a migration that stopped after the first ALTER: re-running must finish, not fail."""
    ks = f"crawler2_v012_{uuid.uuid4().hex[:8]}"
    session = ScyllaSession.connect(settings.scylla, keyspace=ks)
    try:
        full = Migrator(session, settings.scylla, applied_by="it:v012")
        upto11 = Migrator(
            session, settings.scylla, applied_by="it:v012", migrations=full.migrations[:11]
        )
        assert upto11.migrate() == tuple(range(1, 12))
        session.execute_raw(
            f"ALTER TABLE {ks}.fetch_attempts ADD (correlation_id uuid, attempt_number int)"
        )
        with pytest.raises(InvalidRequest):  # the raw statement really does conflict now
            session.execute_raw(
                f"ALTER TABLE {ks}.fetch_attempts ADD (correlation_id uuid, attempt_number int)"
            )
        assert full.migrate()[:1] == (12,)  # later versions (V013...) follow
        assert full.status().up_to_date
        cols = {
            r.column_name
            for r in session.execute_raw(
                "SELECT column_name FROM system_schema.columns "
                f"WHERE keyspace_name = '{ks}' AND table_name = 'review_candidates'"
            )
        }
        assert {"attempt_id", "attempt_number"} <= cols  # the later ALTERs still ran
    finally:
        session.execute_raw(f"DROP KEYSPACE IF EXISTS {ks}")
        session.close()
