"""A policy refusal fetched nothing, so it gives the URL's revisit window back."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from antipiracy_contracts.ids import UrlId
from antipiracy_contracts.models.web import FetchCapability, UrlRef

from crawler2.crawlers.model import FetchResult, Outcome
from crawler2.crawlers.recorder import StorageRecorder
from crawler2.storage.errors import StorageUnavailableError
from crawler2.storage.repositories import UrlAdmissionState
from tests.unit.crawlers.test_recorder_trace import _Objects, _Sink

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
DAY = 24 * 3600.0
URL = UrlRef.of("https://site.test/download/x/")


class Admission:
    def __init__(self, last: datetime | None, *, fail: bool = False) -> None:
        self.last, self.fail, self.writes = last, fail, []

    def admission_states(self, url_ids: Any) -> dict[UrlId, UrlAdmissionState]:
        if self.last is None and not url_ids:
            return {}
        return {URL.url_id: UrlAdmissionState(URL.url_id, self.last, None, None, None, None)}

    def set_last_admitted(self, url_id: UrlId, at: datetime) -> None:
        if self.fail:
            raise StorageUnavailableError("down")
        self.writes.append(at)


def record(outcome: Outcome, admission: Admission, *, retry_s: float = 900.0) -> None:
    recorder = StorageRecorder(
        _Sink(),  # type: ignore[arg-type]
        _Sink(),  # type: ignore[arg-type]
        _Objects(),  # type: ignore[arg-type]
        worker="dev-1:http:1:" + "0" * 32,
        interceptions=admission,  # type: ignore[arg-type]
        revisit_after_s=DAY,
        blocked_retry_s=retry_s,
    )
    result = FetchResult(outcome=outcome, capability=FetchCapability.HTTP, requested_url=URL.url)
    recorder.record(URL, result, started_at=NOW, finished_at=NOW)


@pytest.mark.parametrize("outcome", [Outcome.POLICY_BLOCKED, Outcome.REDIRECT_BUDGET_EXHAUSTED])
def test_a_refusal_makes_the_url_admissible_again_after_the_retry_delay(outcome: Outcome) -> None:
    admission = Admission(NOW - timedelta(seconds=30))  # admitted just before the refusal
    record(outcome, admission)
    (reference,) = admission.writes
    # the gate admits again once now - reference >= revisit_after_s, i.e. 900 s after the refusal
    assert reference + timedelta(seconds=DAY) == NOW + timedelta(seconds=900)


def test_other_outcomes_keep_the_full_window() -> None:
    admission = Admission(NOW)
    record(Outcome.TIMEOUT, admission)
    assert admission.writes == []


def test_an_admission_already_older_than_the_reference_is_left_alone() -> None:
    admission = Admission(NOW - timedelta(days=3))
    record(Outcome.POLICY_BLOCKED, admission)
    assert admission.writes == []


def test_disabled_and_failing_stores_never_break_the_record() -> None:
    admission = Admission(NOW)
    record(Outcome.POLICY_BLOCKED, admission, retry_s=0.0)
    assert admission.writes == []
    record(Outcome.POLICY_BLOCKED, Admission(NOW, fail=True))  # no exception
