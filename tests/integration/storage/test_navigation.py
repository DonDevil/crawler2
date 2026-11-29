"""NavigationRecord persistence (V008, N1-N4) against real Scylla."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from crawler2.core.configuration import Settings
from crawler2.core.configuration.settings import StrictMode
from crawler2.crawlers.policy import (
    Disposition,
    NavigationRecord,
    NavStep,
    Provenance,
    Verdict,
)
from crawler2.storage.scylla import Migrator, ScyllaSession, ScyllaStorage
from crawler2.storage.scylla.navigation import final_status

pytestmark = pytest.mark.integration
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _record(
    domain: str, link: str, *, blocked: bool = False, page: str | None = None
) -> NavigationRecord:
    prov = Provenance(
        link_id=link,
        origin_page_url=page or f"https://{domain}/watch/1",
        link_url=f"https://{domain}/go/1",
        origin_domain=domain,
        chain_id="c1",
        external_hops_consumed=1,
    )
    steps = (NavStep(prov.link_url, Disposition.FETCHED, Verdict.ALLOW_INTERNAL, "internal", 302),)
    mode = StrictMode.EXTERNAL_STRICT
    if not blocked:
        return NavigationRecord(mode, prov, 3, steps, last_fetched_url=prov.link_url)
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

    span = {"newest": NOW + timedelta(days=1), "oldest": NOW - timedelta(days=40)}
    domain_rows = storage.navigation.for_domain(host, **span)
    assert sorted(r.final_status for r in domain_rows) == ["blocked", "completed"]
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


def test_final_status_mapping() -> None:
    assert final_status(_record("a.example", "l")) == "completed"
    assert final_status(_record("a.example", "l", blocked=True)) == "blocked"


def test_upgrade_from_v007_applies_only_v008(settings: Settings) -> None:
    ks = f"crawler2_nav_up_{uuid.uuid4().hex[:8]}"
    session = ScyllaSession.connect(settings.scylla, keyspace=ks)
    try:
        full = Migrator(session, settings.scylla, applied_by="it:up")
        old = Migrator(session, settings.scylla, applied_by="it:up", migrations=full.migrations[:7])
        assert old.migrate() == tuple(range(1, 8))
        assert [m.version for m in full.status().pending] == [8]
        assert full.migrate() == (8,)
        assert full.status().up_to_date
    finally:
        session.execute_raw(f"DROP KEYSPACE IF EXISTS {ks}")
        session.close()
