"""Recorder -> navigation store call path (fake store; no Scylla is contacted)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from antipiracy_contracts.models.blobs import BlobRef
from antipiracy_contracts.models.web import FetchCapability, UrlRef

from crawler2.core.configuration.settings import StrictMode
from crawler2.crawlers.model import FetchResult, Outcome
from crawler2.crawlers.policy import (
    NavigationRecord,
    Provenance,
    TraversalStatus,
)
from crawler2.crawlers.recorder import StorageRecorder, completed_at
from crawler2.storage.errors import InvalidRecordError, StorageUnavailableError

WORKER = "dev-1:http:1:" + "0" * 32
URL = UrlRef.of("http://example.com/")


class _Attempts:
    def __init__(self) -> None:
        self.rows: list[Any] = []

    def record(self, row: Any, *, event: Any = None, **_: Any) -> None:
        self.rows.append(row)


class _Objects:
    def put(self, data: bytes, *, media_type: str | None = None) -> BlobRef:  # pragma: no cover
        raise AssertionError("no body in these tests")


class _Nav:
    def __init__(self, fail_times: int = 0) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_times = fail_times

    def record(
        self, record: NavigationRecord, *, recorded_at: datetime, fetch_attempt_id=None, **_
    ):  # type: ignore[no-untyped-def]
        self.calls.append(
            {"record": record, "recorded_at": recorded_at, "fetch_attempt_id": fetch_attempt_id}
        )
        if len(self.calls) <= self.fail_times:
            raise StorageUnavailableError("scylla down")


def nav(finished_at: str = "2026-11-29T10:08:09.221+00:00", **kw: Any) -> NavigationRecord:
    prov = Provenance(
        link_id="lnk_abc",
        origin_page_url="http://site.test/m",
        link_url="http://site.test/dl",
        origin_domain="site.test",
    )
    return NavigationRecord(
        mode=StrictMode.EXTERNAL_STRICT,
        provenance=prov,
        max_external_hops=3,
        status=kw.pop("status", TraversalStatus.SUCCESS),
        started_at="2026-11-29T10:08:08.651+00:00",
        finished_at=finished_at,
        **kw,
    )


def result(
    outcome: Outcome = Outcome.OK, navigation: NavigationRecord | None = None
) -> FetchResult:
    return FetchResult(
        outcome=outcome,
        capability=FetchCapability.HTTP,
        requested_url=URL.url,
        final_url=URL.url,
        status=200 if outcome is Outcome.OK else None,
        navigation=navigation,
    )


def recorder(store: _Nav | None) -> tuple[StorageRecorder, _Attempts]:
    attempts = _Attempts()
    rec = StorageRecorder(attempts, _Attempts(), _Objects(), worker=WORKER, navigation=store)  # type: ignore[arg-type]
    return rec, attempts


NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def test_navigation_is_persisted_with_attempt_id_and_its_own_completion_time() -> None:
    store = _Nav()
    rec, attempts = recorder(store)
    n = nav()
    attempt = rec.record(URL, result(navigation=n), started_at=NOW, finished_at=NOW)
    assert attempt is not None
    (call,) = store.calls
    assert call["record"] is n
    assert call["fetch_attempt_id"] == attempt.fetch_attempt_id
    assert call["recorded_at"] == datetime(2026, 11, 29, 10, 8, 9, 221000, tzinfo=UTC)
    assert call["recorded_at"] != NOW  # the traversal's time, not the recorder's
    assert call["recorded_at"].utcoffset() == timedelta(0)
    assert len(attempts.rows) == 1


def test_timezone_offset_is_preserved_not_rewritten() -> None:
    store = _Nav()
    rec, _ = recorder(store)
    rec.record(
        URL,
        result(navigation=nav("2026-11-29T15:38:09.221+05:30")),
        started_at=NOW,
        finished_at=NOW,
    )
    got = store.calls[0]["recorded_at"]
    assert got.utcoffset() == timedelta(hours=5, minutes=30)
    assert got == datetime(2026, 11, 29, 10, 8, 9, 221000, tzinfo=UTC)  # same instant


def test_no_navigation_no_call_and_no_store_no_error() -> None:
    store = _Nav()
    rec, attempts = recorder(store)
    rec.record(URL, result(navigation=None), started_at=NOW, finished_at=NOW)
    assert store.calls == []
    assert len(attempts.rows) == 1
    rec2, _ = recorder(None)
    rec2.record(URL, result(navigation=nav()), started_at=NOW, finished_at=NOW)  # no store: ok


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (Outcome.OK, TraversalStatus.SUCCESS),
        (Outcome.POLICY_BLOCKED, TraversalStatus.POLICY_BLOCKED),
        (Outcome.REDIRECT_BUDGET_EXHAUSTED, TraversalStatus.BUDGET_EXHAUSTED),
        (Outcome.NETWORK_ERROR, TraversalStatus.FETCH_FAILED),
        (Outcome.TIMEOUT, TraversalStatus.TIMEOUT),
    ],
)
def test_every_completed_outcome_is_persisted_with_its_original_status(
    outcome: Outcome, status: TraversalStatus
) -> None:
    store = _Nav()
    rec, _ = recorder(store)
    rec.record(URL, result(outcome, nav(status=status)), started_at=NOW, finished_at=NOW)
    assert [c["record"].status for c in store.calls] == [status]


def test_non_attempts_record_nothing() -> None:
    store = _Nav()
    rec, attempts = recorder(store)
    assert (
        rec.record(URL, result(Outcome.FETCHER_UNAVAILABLE, nav()), started_at=NOW, finished_at=NOW)
        is None
    )
    assert store.calls == []
    assert attempts.rows == []


def test_storage_failure_propagates_and_a_retry_carries_the_same_identity_and_time() -> None:
    store = _Nav(fail_times=1)
    rec, _ = recorder(store)
    n = nav()
    with pytest.raises(StorageUnavailableError):
        rec.record(URL, result(navigation=n), started_at=NOW, finished_at=NOW)
    later = NOW + timedelta(minutes=5)
    # the same record retried (e.g. by a caller that holds it) keeps its timestamp: it does not
    # follow the recorder's clock
    rec.record(URL, result(navigation=n), started_at=later, finished_at=later)
    first, second = store.calls
    assert first["record"] is second["record"]
    assert first["recorded_at"] == second["recorded_at"]


def test_unusable_finished_at_falls_back_to_the_recorder_time() -> None:
    for bad in ("", "not-a-time", "2026-11-29T10:08:09"):  # empty, garbage, naive
        assert completed_at(replace(nav(), finished_at=bad), NOW) == NOW


def test_to_dict_carries_resume_and_charged_url_exactly_and_none_stays_none() -> None:
    base = nav()
    doc = base.to_dict()
    assert doc["resume_url"] is None
    assert doc["charged_url"] is None
    prov = replace(
        base.provenance,
        resume_url="https://e2.example/x?a=1",
        charged_url="https://e2.example/x?a=1",
    )
    doc = replace(base, provenance=prov).to_dict()
    assert doc["resume_url"] == "https://e2.example/x?a=1"
    assert doc["charged_url"] == "https://e2.example/x?a=1"
    import json

    assert json.loads(json.dumps(doc))["resume_url"] == doc["resume_url"]
    # existing keys are unchanged
    assert {
        "link_id",
        "chain_id",
        "status",
        "started_at",
        "finished_at",
        "surface",
        "steps",
    } <= set(doc)


def test_an_invalid_record_is_logged_and_dropped_not_retried_forever() -> None:
    class _Bad(_Nav):
        def record(self, record, *, recorded_at, fetch_attempt_id=None, **kw):  # type: ignore[no-untyped-def]
            super().record(record, recorded_at=recorded_at, fetch_attempt_id=fetch_attempt_id, **kw)
            raise InvalidRecordError("navigation record has an empty origin_domain")

    store = _Bad()
    rec, attempts = recorder(store)
    attempt = rec.record(URL, result(navigation=nav()), started_at=NOW, finished_at=NOW)
    assert attempt is not None  # the attempt stays recorded and the task completes
    assert len(attempts.rows) == 1
    assert len(store.calls) == 1
