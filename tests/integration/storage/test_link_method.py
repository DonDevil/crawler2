"""V013: ``links_by_page_version.method`` against real Scylla."""

from __future__ import annotations

import uuid

import pytest
from antipiracy_contracts.events.web import UrlsDiscovered
from antipiracy_contracts.models.web import DiscoveredLink, LinkRelation

from crawler2.core.configuration import Settings
from crawler2.storage.scylla import Migrator, ScyllaSession, ScyllaStorage
from tests.fixtures.contracts import T0, page_observation, url

pytestmark = pytest.mark.integration


def _host() -> str:
    return f"m{uuid.uuid4().hex[:8]}.example"


def test_method_is_persisted_and_replay_is_idempotent(storage: ScyllaStorage) -> None:
    host = _host()
    source, form_target, anchor_target = url("src", host), url("form", host), url("a", host)
    page = page_observation(source, at=T0)
    outlinks = (
        DiscoveredLink(target=form_target, relation=LinkRelation.FORM_ACTION, method="POST"),
        DiscoveredLink(target=anchor_target, relation=LinkRelation.ANCHOR),
    )
    discovered = UrlsDiscovered(
        page_observation_id=page.observation_id,
        page=source,
        page_version_id=page.page_version_id,
        links=outlinks,
    )
    storage.links.record(discovered, observed_at=T0)
    storage.links.record(discovered, observed_at=T0)
    out = storage.links.links_of(page.page_version_id)
    assert len(out) == 2
    assert set(out) == set(outlinks)
    assert {link.relation: link.method for link in out} == {
        LinkRelation.FORM_ACTION: "POST",
        LinkRelation.ANCHOR: None,
    }


def test_a_row_written_before_v013_reads_back_method_none(storage: ScyllaStorage) -> None:
    host = _host()
    source, target = url("old-src", host), url("old", host)
    page = page_observation(source, at=T0)
    ks = storage.session.keyspace
    storage.session.execute_raw(  # the V012-era INSERT: no method column named
        f"INSERT INTO {ks}.links_by_page_version (page_version_id, target_url_id, relation, "
        f"target_url, anchor_text, nofollow) VALUES ({page.page_version_id.uuid}, "
        f"{target.url_id.uuid}, 'anchor', '{target.url}', 'old', false)"
    )
    (link,) = storage.links.links_of(page.page_version_id)
    assert link.method is None
    assert link.relation is LinkRelation.ANCHOR


def test_a_half_applied_v013_can_be_rerun(settings: Settings) -> None:
    """The column already exists (the ALTER ran, the history row did not): a re-run must finish."""
    ks = f"crawler2_v013_{uuid.uuid4().hex[:8]}"
    session = ScyllaSession.connect(settings.scylla, keyspace=ks)
    try:
        full = Migrator(session, settings.scylla, applied_by="it:v013")
        upto12 = Migrator(
            session, settings.scylla, applied_by="it:v013", migrations=full.migrations[:12]
        )
        assert upto12.migrate() == tuple(range(1, 13))
        session.execute_raw(f"ALTER TABLE {ks}.links_by_page_version ADD (method text)")
        assert full.migrate()[:1] == (13,)  # later migrations follow in the same run
        assert full.status().up_to_date
    finally:
        session.execute_raw(f"DROP KEYSPACE IF EXISTS {ks}")
        session.close()
