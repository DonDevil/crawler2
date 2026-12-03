"""NavigationRecord persistence (V008, N1-N4) against real Scylla."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from antipiracy_contracts.ids import FetchAttemptId

from crawler2.core.configuration import Settings
from crawler2.core.configuration.settings import StrictMode
from crawler2.crawlers.policy import (
    Disposition,
    LinkClass,
    NavigationRecord,
    NavStep,
    Provenance,
    TraversalStatus,
    Verdict,
)
from crawler2.storage.errors import InvalidRecordError, StorageUnavailableError
from crawler2.storage.scylla import Migrator, ScyllaSession, ScyllaStorage
from crawler2.storage.scylla.navigation import ScyllaNavigationRepository, final_status

pytestmark = pytest.mark.integration
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _record(
    domain: str,
    link: str,
    *,
    blocked: bool = False,
    page: str | None = None,
    status: TraversalStatus | None = None,
    chain_id: str = "c1",
    link_kind: str = "download_button",
    confidence: float = 0.875,
) -> NavigationRecord:
    prov = Provenance(
        link_id=link,
        origin_page_url=page or f"https://{domain}/watch/1",
        link_url=f"https://{domain}/go/1",
        origin_domain=domain,
        chain_id=chain_id,
        external_hops_consumed=1,
        link_class=LinkClass.CANDIDATE_DOWNLOAD,
        link_kind=link_kind,
        classification_confidence=confidence,
        strict_mode="external_strict",
        resume_url=f"https://{domain}/resume",
        charged_url="https://cdn.example/f",
        max_external_hops=3,
    )
    steps = (
        NavStep(
            prov.link_url,
            Disposition.FETCHED,
            Verdict.ALLOW_INTERNAL,
            "internal",
            302,
            at="2026-11-20T11:59:58.123+00:00",
        ),
    )
    common: dict[str, Any] = {
        "started_at": "2026-11-20T11:59:57.500+00:00",
        "finished_at": "2026-11-20T12:00:00.250+00:00",
        "surface": "browser",
    }
    mode = StrictMode.EXTERNAL_STRICT
    if not blocked:
        return NavigationRecord(
            mode,
            prov,
            3,
            steps,
            last_fetched_url=prov.link_url,
            status=status or TraversalStatus.SUCCESS,
            **common,
        )
    return NavigationRecord(
        mode,
        prov,
        3,
        steps,
        last_fetched_url=prov.link_url,
        blocked_source_url=prov.link_url,
        blocked_url="https://ads.example/x",
        blocked_source_domain=domain,
        blocked_domain="ads.example",
        blocked_verdict=Verdict.BLOCK_EXTERNAL,
        stop_reason="external_not_permitted",
        status=status or TraversalStatus.POLICY_BLOCKED,
        **common,
    )


@pytest.fixture
def host() -> str:
    return f"h{uuid.uuid4().hex[:8]}.example"


def test_record_is_idempotent_and_queryable_everywhere(storage: ScyllaStorage, host: str) -> None:
    ok, blocked = _record(host, f"{host}#1"), _record(host, f"{host}#2", blocked=True)
    for rec in (ok, blocked, blocked):  # replay of `blocked` must not duplicate rows
        storage.navigation.record(rec, recorded_at=NOW)

    assert [r.final_status for r in storage.navigation.by_link(f"{host}#2")] == ["blocked"]
    latest = storage.navigation.latest(f"{host}#2")
    assert latest is not None
    assert latest.blocked_url == "https://ads.example/x"
    assert latest.steps[0]["disposition"] == "fetched"
    assert storage.navigation.latest(f"{host}#none") is None

    span: dict[str, Any] = {"newest": NOW + timedelta(days=1), "oldest": NOW - timedelta(days=40)}
    domain_rows = storage.navigation.for_domain(host, **span)
    assert sorted(r.final_status or "" for r in domain_rows) == ["blocked", "completed"]
    blocked_rows = storage.navigation.for_domain(host, blocked_only=True, **span)
    assert [r.blocked_domain for r in blocked_rows] == ["ads.example"]
    by_page = storage.navigation.for_source_page(f"https://{host}/watch/1", **span)
    assert len(by_page) == 2


def test_each_retry_is_kept_in_the_link_partition(storage: ScyllaStorage, host: str) -> None:
    rec = _record(host, f"{host}#r")
    storage.navigation.record(rec, recorded_at=NOW)
    storage.navigation.record(rec, recorded_at=NOW + timedelta(minutes=5))
    rows = storage.navigation.by_link(f"{host}#r")
    assert [r.recorded_at for r in rows] == [NOW + timedelta(minutes=5), NOW]


@pytest.mark.parametrize("status", list(TraversalStatus))
def test_exact_status_survives_and_coarse_status_is_derived(
    storage: ScyllaStorage, host: str, status: TraversalStatus
) -> None:
    rec = _record(host, f"{host}#{status.value}", blocked=True, status=status)
    storage.navigation.record(rec, recorded_at=NOW)
    row = storage.navigation.latest(f"{host}#{status.value}")
    assert row is not None
    assert row.status == status.value
    assert row.final_status == final_status(rec)
    span: dict[str, Any] = {"newest": NOW + timedelta(days=1), "oldest": NOW - timedelta(days=1)}
    assert [r.status for r in storage.navigation.for_domain(host, **span)] == [status.value]
    assert [r.status for r in storage.navigation.for_domain(host, blocked_only=True, **span)] == [
        status.value
    ]


def test_every_phase3_field_reads_back(storage: ScyllaStorage, host: str) -> None:
    attempt = FetchAttemptId.new()
    rec = _record(host, f"{host}#all", blocked=True)
    storage.navigation.record(rec, recorded_at=NOW, fetch_attempt_id=attempt)
    row = storage.navigation.latest(f"{host}#all")
    assert row is not None
    assert row.recorded_at == NOW
    assert row.started_at == datetime(2026, 11, 20, 11, 59, 57, 500000, tzinfo=UTC)
    assert row.finished_at == datetime(2026, 11, 20, 12, 0, 0, 250000, tzinfo=UTC)
    assert row.surface == "browser"
    assert row.link_kind == "download_button"
    assert row.classification_confidence == 0.875
    assert row.strict_mode == "external_strict"
    assert row.resume_url == f"https://{host}/resume"
    assert row.charged_url == "https://cdn.example/f"
    assert row.link_class == "candidate_download"
    assert row.mode == "external_strict"
    assert row.max_external_hops == 3
    assert row.external_hops_consumed == 1
    assert row.chain_id == "c1"
    assert row.fetch_attempt_id == str(attempt.uuid)
    assert row.blocked_verdict == "block_external"
    assert row.steps[0]["at"] == "2026-11-20T11:59:58.123+00:00"
    assert row.steps[0]["status"] == 302


def test_empty_chain_id_is_valid(storage: ScyllaStorage, host: str) -> None:
    storage.navigation.record(_record(host, f"{host}#e", chain_id=""), recorded_at=NOW)
    row = storage.navigation.latest(f"{host}#e")
    assert row is not None
    assert row.chain_id == ""


def test_distinct_attempts_under_one_link_do_not_overwrite(
    storage: ScyllaStorage, host: str
) -> None:
    link = f"{host}#multi"
    first = _record(host, link, blocked=True, status=TraversalStatus.TIMEOUT)
    second = _record(host, link, status=TraversalStatus.SUCCESS)
    storage.navigation.record(first, recorded_at=NOW)
    storage.navigation.record(second, recorded_at=NOW + timedelta(seconds=30))
    storage.navigation.record(first, recorded_at=NOW)  # retry of the first: no duplicate
    rows = storage.navigation.by_link(link)
    assert [r.status for r in rows] == ["success", "timeout"]


@pytest.mark.parametrize("field", ["origin_domain", "link_id", "origin_page_url"])
def test_missing_identity_is_rejected_before_any_write(
    storage: ScyllaStorage, host: str, field: str
) -> None:
    good = _record(host, f"{host}#bad")
    overrides: dict[str, Any] = {field: ""}
    bad = replace(good, provenance=replace(good.provenance, **overrides))
    with pytest.raises(InvalidRecordError, match=field):
        storage.navigation.record(bad, recorded_at=NOW)
    assert storage.navigation.by_link(f"{host}#bad") == []
    assert (
        storage.navigation.for_domain(
            host, newest=NOW + timedelta(days=1), oldest=NOW - timedelta(days=1)
        )
        == []
    )


def test_naive_times_are_refused(storage: ScyllaStorage, host: str) -> None:
    rec = replace(_record(host, f"{host}#n"), finished_at="2026-11-20T12:00:00")
    with pytest.raises(InvalidRecordError, match="timezone"):
        storage.navigation.record(rec, recorded_at=NOW)
    with pytest.raises(InvalidRecordError, match="timezone-aware"):
        storage.navigation.record(_record(host, f"{host}#n"), recorded_at=NOW.replace(tzinfo=None))


def test_final_status_mapping() -> None:
    expected = {
        TraversalStatus.SUCCESS: "completed",
        TraversalStatus.POLICY_BLOCKED: "blocked",
        TraversalStatus.BUDGET_EXHAUSTED: "blocked",
        TraversalStatus.FETCH_FAILED: "failed",
        TraversalStatus.TIMEOUT: "failed",
        TraversalStatus.REDIRECT_LOOP: "stopped",
        TraversalStatus.REDIRECT_LIMIT: "stopped",
        TraversalStatus.SSRF_BLOCKED: "stopped",
    }
    for status, coarse in expected.items():
        assert final_status(_record("a.example", "l", status=status)) == coarse


def test_store_unavailable_is_raised_not_swallowed(storage: ScyllaStorage, host: str) -> None:
    class Down:
        def bind(self, *args: Any) -> Any:
            return storage.session.bind(*args)

        def logged_batch(self, *args: Any) -> Any:
            return storage.session.logged_batch(*args)

        def execute(self, *_: Any) -> Any:
            raise StorageUnavailableError("down")

    repo = ScyllaNavigationRepository(Down())  # type: ignore[arg-type]
    with pytest.raises(StorageUnavailableError):
        repo.record(_record(host, f"{host}#d"), recorded_at=NOW)
    assert storage.navigation.by_link(f"{host}#d") == []


def test_same_millisecond_distinct_attempts_both_survive(storage: ScyllaStorage, host: str) -> None:
    """Same link_id, chain_id and recorded_at millisecond; only the attempt id differs."""
    link = f"{host}#collide"
    rec_a = _record(host, link, status=TraversalStatus.TIMEOUT)
    rec_b = _record(host, link, blocked=True, status=TraversalStatus.POLICY_BLOCKED)
    id_a, id_b = FetchAttemptId.new(), FetchAttemptId.new()
    for _ in range(2):  # the second round replays both attempts
        storage.navigation.record(rec_a, recorded_at=NOW, fetch_attempt_id=id_a)
        storage.navigation.record(rec_b, recorded_at=NOW, fetch_attempt_id=id_b)
    rows = storage.navigation.by_link(link)
    assert {r.fetch_attempt_id: r.status for r in rows} == {
        str(id_a.uuid): "timeout",
        str(id_b.uuid): "policy_blocked",
    }
    assert len(rows) == 2
    span: dict[str, Any] = {"newest": NOW + timedelta(days=1), "oldest": NOW - timedelta(days=1)}
    assert len(storage.navigation.for_domain(host, **span)) == 2
    assert len(storage.navigation.for_source_page(f"https://{host}/watch/1", **span)) == 2
    assert len(storage.navigation.for_domain(host, blocked_only=True, **span)) == 1


def test_attempt_identity_without_an_attempt_id_is_deterministic(
    storage: ScyllaStorage, host: str
) -> None:
    link = f"{host}#derived"
    a = _record(host, link, status=TraversalStatus.TIMEOUT)
    b = _record(host, link, status=TraversalStatus.FETCH_FAILED)
    for rec in (a, b, a, b):
        storage.navigation.record(rec, recorded_at=NOW)
    rows = storage.navigation.by_link(link)
    assert sorted(r.status or "" for r in rows) == ["fetch_failed", "timeout"]
    assert all(r.fetch_attempt_id is None and r.attempt_id for r in rows)


def test_upgrade_path_keeps_legacy_rows_and_adds_attempt_tables(settings: Settings) -> None:
    ks = f"crawler2_nav_up_{uuid.uuid4().hex[:8]}"
    session = ScyllaSession.connect(settings.scylla, keyspace=ks)
    try:
        full = Migrator(session, settings.scylla, applied_by="it:up")
        assert [m.version for m in full.migrations][7:10] == [8, 9, 10]  # later versions may follow
        v8 = Migrator(session, settings.scylla, applied_by="it:up", migrations=full.migrations[:8])
        assert v8.migrate() == tuple(range(1, 9))
        session.execute_raw(
            f"INSERT INTO {ks}.navigation_by_link (link_id, recorded_at, chain_id, final_status) "
            "VALUES ('legacy', '2026-11-01 00:00:00+0000', 'c', 'blocked')"
        )
        v9 = Migrator(session, settings.scylla, applied_by="it:up", migrations=full.migrations[:9])
        assert v9.migrate() == (9,)  # V008 -> V009
        after_v9 = tuple(m.version for m in full.migrations[9:])  # V010 and anything later
        assert tuple(m.version for m in full.status().pending) == after_v9
        assert full.migrate() == after_v9  # V009 -> latest
        assert full.status().up_to_date
        repo = ScyllaNavigationRepository(session)
        legacy = repo.latest("legacy")
        assert legacy is not None
        assert (legacy.final_status, legacy.status, legacy.attempt_id) == ("blocked", None, None)
        repo.record(_record("up.example", "up#1", blocked=True), recorded_at=NOW)
        repo.record(_record("up.example", "legacy"), recorded_at=NOW)
        latest = repo.latest("up#1")
        assert latest is not None
        assert latest.status == "policy_blocked"
        assert len(repo.by_link("legacy")) == 2  # legacy row + new attempt, both visible
        tables = {
            r.table_name
            for r in session.execute_raw(
                f"SELECT table_name FROM system_schema.tables WHERE keyspace_name = '{ks}'"
            )
        }
        assert {"navigation_by_link", "navigation_by_link_v2"} <= tables  # nothing dropped
        assert {"review_candidates", "review_candidate_sightings"} <= tables  # V011 added
    finally:
        session.execute_raw(f"DROP KEYSPACE IF EXISTS {ks}")
        session.close()


@pytest.mark.parametrize("status", list(TraversalStatus))
def test_all_seven_exact_statuses_roundtrip_through_every_access_path(
    storage: ScyllaStorage, host: str, status: TraversalStatus
) -> None:
    link = f"{host}#{status.value}"
    rec = _record(host, link, blocked=True, status=status)
    storage.navigation.record(rec, recorded_at=NOW, fetch_attempt_id=FetchAttemptId.new())
    span: dict[str, Any] = {"newest": NOW + timedelta(days=1), "oldest": NOW - timedelta(days=1)}
    paths = [
        storage.navigation.by_link(link),
        storage.navigation.for_domain(host, **span),
        storage.navigation.for_domain(host, blocked_only=True, **span),
        storage.navigation.for_source_page(f"https://{host}/watch/1", **span),
    ]
    for i, rows in enumerate(paths):
        assert [r.status for r in rows] == [status.value]
        if i != 2:  # N4 (blocked list) carries the exact status only
            assert [r.final_status for r in rows] == [final_status(rec)]  # derived from exact


def test_invalid_status_and_url_are_invalid_records_not_bare_errors(
    storage: ScyllaStorage, host: str
) -> None:
    good = _record(host, f"{host}#inv")
    with pytest.raises(InvalidRecordError, match="status"):
        storage.navigation.record(replace(good, status="bogus"), recorded_at=NOW)  # type: ignore[arg-type]
    bad_url = replace(good, provenance=replace(good.provenance, origin_page_url="not a url"))
    with pytest.raises(InvalidRecordError, match="origin_page_url"):
        storage.navigation.record(bad_url, recorded_at=NOW)
    nan = replace(good, provenance=replace(good.provenance, classification_confidence=float("nan")))
    with pytest.raises(InvalidRecordError, match="confidence"):
        storage.navigation.record(nan, recorded_at=NOW)
    assert storage.navigation.by_link(f"{host}#inv") == []


def test_same_millisecond_ordering_is_deterministic(storage: ScyllaStorage, host: str) -> None:
    link = f"{host}#order"
    ids = [FetchAttemptId.new() for _ in range(4)]
    for i in ids:
        storage.navigation.record(_record(host, link), recorded_at=NOW, fetch_attempt_id=i)
    first = [r.attempt_id for r in storage.navigation.by_link(link)]
    assert len(first) == 4
    assert first == sorted(
        first, key=lambda a: a or ""
    )  # ties follow the clustering order (attempt_id ASC)
    assert [r.attempt_id for r in storage.navigation.by_link(link)] == first
    page = [r.attempt_id for r in storage.navigation.by_link(link, limit=2)]
    assert page == first[:2]


def test_review_candidate_kind_is_distinct_and_keeps_low_confidence(
    storage: ScyllaStorage, host: str
) -> None:
    """The additive ``review_candidate`` link_kind needs no schema change (link_kind is text)."""
    rev = _record(host, f"{host}#rev", link_kind="review_candidate", confidence=0.4)
    cand = _record(host, f"{host}#cand")
    for rec in (rev, cand, rev):  # replay must not duplicate
        storage.navigation.record(rec, recorded_at=NOW)
    got = storage.navigation.by_link(f"{host}#rev")
    assert [(r.link_kind, r.classification_confidence) for r in got] == [("review_candidate", 0.4)]
    assert got[0].origin_page_url == f"https://{host}/watch/1"
    assert got[0].link_url == f"https://{host}/go/1"
    other = storage.navigation.latest(f"{host}#cand")
    assert other is not None
    assert other.link_kind == "download_button"
