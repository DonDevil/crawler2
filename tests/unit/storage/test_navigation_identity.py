"""Deterministic attempt identity (V010 fallback) without a database."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from antipiracy_contracts.ids import FetchAttemptId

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
from crawler2.storage.scylla.navigation import attempt_identity

T = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _rec(**kw: Any) -> NavigationRecord:
    prov = Provenance(
        link_id="l", origin_page_url="https://a.example/p", link_url="https://a.example/g",
        origin_domain="a.example", chain_id="c", external_hops_consumed=0,
        link_class=LinkClass.ORDINARY,
    )  # fmt: skip
    step = NavStep("https://a.example/g", Disposition.FETCHED, Verdict.ALLOW_INTERNAL, "r", 200,
                   at="2026-11-20T12:00:00+00:00")  # fmt: skip
    return NavigationRecord(
        StrictMode.EXTERNAL_STRICT, prov, 3, (step,),
        status=TraversalStatus.SUCCESS,
        started_at="2026-11-20T11:59:59+00:00", finished_at="2026-11-20T12:00:00+00:00",
        **kw,
    )  # fmt: skip


def test_fallback_identity_is_stable_and_not_random() -> None:
    assert attempt_identity(_rec(), T, None) == attempt_identity(_rec(), T, None)


def test_fallback_identity_is_timezone_representation_independent() -> None:
    from datetime import timedelta, timezone

    other = T.astimezone(timezone(timedelta(hours=5, minutes=30)))
    assert attempt_identity(_rec(), T, None) == attempt_identity(_rec(), other, None)


def test_fallback_identity_separates_different_records() -> None:
    a = _rec()
    b = replace(a, status=TraversalStatus.TIMEOUT)
    c = replace(a, pending_url="https://a.example/next")
    assert len({attempt_identity(x, T, None) for x in (a, b, c)}) == 3


def test_supplied_attempt_id_wins() -> None:
    fid = FetchAttemptId.new()
    assert attempt_identity(_rec(), T, fid) == fid.uuid
