# ruff: noqa: PT018, E501
"""Operational API against real Scylla: review decisions, the jobs registry, trace reads, the sandbox recreate."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from antipiracy_contracts.ids import CorrelationId, CrawlJobId

from crawler2.core.configuration import Settings
from crawler2.ops_api.backend import ScyllaOpsBackend
from crawler2.ops_api.server import OpsError
from crawler2.storage.scylla import ScyllaStorage
from crawler2.storage.scylla.review_candidates import ReviewCandidate
from tests.fixtures.contracts import fetch_attempt, url

pytestmark = pytest.mark.integration
T0 = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _candidate(host: str, n: int = 1) -> ReviewCandidate:
    return ReviewCandidate(
        link_id=f"{host}#{n}",
        origin_page_url=f"https://{host}/w/{n}",
        candidate_url="https://mirror.example/g",
        origin_domain=host,
        candidate_domain="mirror.example",
        strict_mode="external_strict",
        classification_confidence=0.4,
        classification_reasons=("external_nofollow",),
    )


@pytest.fixture
def backend(storage: ScyllaStorage, settings: Settings) -> ScyllaOpsBackend:
    return ScyllaOpsBackend(storage, writer=storage, migrator_settings=settings.scylla)


def test_a_reviewer_decision_supersedes_new_and_a_later_one_supersedes_it(
    storage: ScyllaStorage,
) -> None:
    host = f"ops-{uuid.uuid4().hex[:8]}.example"
    cand = _candidate(host)
    storage.review_candidates.record(cand, observed_at=T0)
    repo = storage.review_candidates
    assert repo.get(host, cand.candidate_id).review_status == "new"  # type: ignore[union-attr]
    assert (
        repo.set_review_status(host, cand.candidate_id, "confirmed", decided_at=datetime.now(UTC))
        is True
    )
    assert repo.get(host, cand.candidate_id).review_status == "confirmed"  # type: ignore[union-attr]
    repo.set_review_status(
        host, cand.candidate_id, "rejected", decided_at=datetime.now(UTC) + timedelta(seconds=1)
    )
    assert repo.get(host, cand.candidate_id).review_status == "rejected"  # type: ignore[union-attr]
    # a new sighting of the same lead must not reset a reviewer's decision back to "new"
    storage.review_candidates.record(cand, observed_at=T0 + timedelta(hours=1))
    assert repo.get(host, cand.candidate_id).review_status == "rejected"  # type: ignore[union-attr]


def test_status_change_refuses_unknown_leads_and_statuses(storage: ScyllaStorage) -> None:
    from crawler2.storage.errors import InvalidRecordError

    host = f"ops-{uuid.uuid4().hex[:8]}.example"
    repo = storage.review_candidates
    assert (
        repo.set_review_status(host, uuid.uuid4(), "confirmed", decided_at=datetime.now(UTC))
        is False
    )
    cand = _candidate(host)
    repo.record(cand, observed_at=T0)
    with pytest.raises(InvalidRecordError):
        repo.set_review_status(host, cand.candidate_id, "deleted", decided_at=datetime.now(UTC))
    assert repo.get(host, cand.candidate_id).review_status == "new"  # type: ignore[union-attr]


def test_backend_review_flow_and_errors(backend: ScyllaOpsBackend, storage: ScyllaStorage) -> None:
    host = f"ops-{uuid.uuid4().hex[:8]}.example"
    cand = _candidate(host)
    storage.review_candidates.record(cand, observed_at=T0)
    listed = backend.review_list(host, None, 10)["candidates"]
    assert [c["candidate_id"] for c in listed] == [str(cand.candidate_id)] and listed[0][
        "review_status"
    ] == "new"
    out = backend.review_set_status(host, str(cand.candidate_id), "ignored", "tester")
    assert out["review_status"] == "ignored" and out["decided_by"] == "tester"
    assert [c["review_status"] for c in backend.review_list(host, "ignored", 10)["candidates"]] == [
        "ignored"
    ]
    assert backend.review_list(host, "confirmed", 10)["candidates"] == []
    with pytest.raises(OpsError) as e:
        backend.review_set_status(host, str(uuid.uuid4()), "ignored", "tester")
    assert e.value.status == 404
    with pytest.raises(OpsError) as e:
        backend.review_set_status(host, "not-a-uuid", "ignored", "tester")
    assert e.value.status == 400


def test_backend_without_a_writer_cannot_change_status(
    storage: ScyllaStorage, settings: Settings
) -> None:
    ro = ScyllaOpsBackend(storage, writer=None, migrator_settings=settings.scylla)
    with pytest.raises(OpsError) as e:
        ro.review_set_status("a.example", str(uuid.uuid4()), "ignored", "x")
    assert e.value.status == 503 and e.value.code == "writer_not_configured"


def test_jobs_registry_reads(backend: ScyllaOpsBackend, storage: ScyllaStorage) -> None:
    old, new = CrawlJobId.new(), CrawlJobId.new()
    storage.crawl_jobs.register(old, kind="seeds", source="ops-test", label=None, started_at=T0)
    storage.crawl_jobs.register(
        new, kind="search", source="ops-test", label="l", started_at=T0 + timedelta(days=400)
    )
    storage.crawl_jobs.finish(old, finished_at=T0 + timedelta(minutes=1))
    got = backend.job_get(str(old))
    assert got["status"] == "finished" and got["kind"] == "seeds"
    assert backend.job_get(str(new))["status"] == "unknown"  # never reported as "running"
    ids = [j["crawl_job_id"] for j in backend.jobs_recent(200)["jobs"]]
    assert ids.index(str(new)) < ids.index(str(old))  # newest first
    with pytest.raises(OpsError) as e:
        backend.job_get(str(CrawlJobId.new()))
    assert e.value.status == 404
    with pytest.raises(OpsError) as e:
        backend.job_get("not-an-id")
    assert e.value.status == 400


def test_trace_reads_and_ready(backend: ScyllaOpsBackend, storage: ScyllaStorage) -> None:
    corr = CorrelationId.new()
    target = url(f"/ops/{uuid.uuid4().hex[:8]}", host=f"ops-{uuid.uuid4().hex[:6]}.example")
    a1 = fetch_attempt(target, at=T0, seed="o1")  # type: ignore[arg-type]
    a2 = fetch_attempt(target, at=T0 + timedelta(minutes=1), seed="o2")  # type: ignore[arg-type]
    storage.fetch_attempts.record(a1, correlation_id=corr, attempt_number=1)
    storage.fetch_attempts.record(a2, correlation_id=corr, attempt_number=2)
    t = backend.trace_correlation(str(corr), 10)
    assert [a["attempt_number"] for a in t["attempts"]] == [2, 1]
    one = backend.trace_attempt(str(a1.fetch_attempt_id))
    assert one["attempt_id"] == str(a1.fetch_attempt_id) and "headers" not in one
    from antipiracy_contracts.ids import FetchAttemptId

    with pytest.raises(OpsError) as e:
        backend.trace_attempt(str(FetchAttemptId.new()))  # well-formed but unknown
    assert e.value.status == 404
    with pytest.raises(OpsError) as e:
        backend.trace_attempt("fat_" + "0" * 32)  # malformed id is a client error, not a 404
    assert e.value.status == 400
    with pytest.raises(OpsError) as e:
        backend.trace_correlation("garbage", 10)
    assert e.value.status == 400
    ready = backend.ready()
    assert ready["scylla"] == "ok" and ready["schema_up_to_date"] is True
    assert ready["redis"] == "not_checked" and ready["minio"] == "not_checked"  # honest, not faked


def test_sandbox_recreate_drops_and_rebuilds_only_the_named_sandbox(
    storage: ScyllaStorage, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from crawler2.ops_api.cli import _sandbox

    ks = f"crawler2_demo_ops{uuid.uuid4().hex[:6]}"
    monkeypatch.setenv("CRAWLER2_OPS_SANDBOX_KEYSPACE", ks)
    monkeypatch.setenv("CRAWLER2_OPS_SANDBOX_REDIS_NAMESPACE", "crawler2-demo-test")
    resetter = _sandbox(settings)
    assert resetter is not None
    try:
        resetter._recreate(ks)  # first run creates and migrates
        marker = storage.session.execute_raw(
            f"SELECT keyspace_name FROM system_schema.keyspaces WHERE keyspace_name = '{ks}'"
        )
        assert len(marker) == 1
        storage.session.execute_raw(f"CREATE TABLE {ks}.leftover (a int PRIMARY KEY)")
        resetter._recreate(
            ks
        )  # second run drops everything, including the extra table, and re-migrates
        tables = {
            r.table_name
            for r in storage.session.execute_raw(
                f"SELECT table_name FROM system_schema.tables WHERE keyspace_name = '{ks}'"
            )
        }
        assert "leftover" not in tables and "crawl_jobs" in tables
        live = {
            r.table_name
            for r in storage.session.execute_raw(
                f"SELECT table_name FROM system_schema.tables WHERE keyspace_name = '{storage.session.keyspace}'"
            )
        }
        assert "crawl_jobs" in live  # the test's own keyspace was untouched
    finally:
        storage.session.execute_raw(f"DROP KEYSPACE IF EXISTS {ks}")
