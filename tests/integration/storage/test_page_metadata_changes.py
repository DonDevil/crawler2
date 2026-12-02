"""Title-only edits are metadata changes (V016), never content revisions, on real Scylla."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from antipiracy_contracts.digests import ContentDigest
from antipiracy_contracts.events.web import PageObserved
from antipiracy_contracts.ids import ObservationId, PageRevisionId, PageVersionId
from antipiracy_contracts.models.web import UrlRef
from antipiracy_contracts.ownership import Component

from crawler2.extraction.archival import ArchivalProfile
from crawler2.extraction.service import PageIntelligenceService
from crawler2.storage.objectstore import S3ObjectStore
from crawler2.storage.scylla import ScyllaStorage
from tests.fixtures.contracts import T0, event_of, page_observation

pytestmark = pytest.mark.integration
INSTANCE = "dev-1:extraction:1:" + "0" * 32


def _ids(page: UrlRef) -> tuple[PageRevisionId, PageVersionId]:
    d = ContentDigest.of_bytes(uuid.uuid4().bytes)
    return PageRevisionId.of(page.url_id, "n", d), PageVersionId.of(page.url_id, d)


def _page() -> UrlRef:
    return UrlRef.of(f"https://site.example/{uuid.uuid4().hex}/watch")


def _html(title: str, body: str = "Episode 1") -> bytes:
    return (
        f"<html><head><title>{title}</title></head><body><main><h1>{body}</h1>"
        f'<a href="/next">next</a><video src="/v/{body}.m3u8"></video></main></body></html>'
    ).encode()


class Env:
    def __init__(self, storage: ScyllaStorage, objects: S3ObjectStore) -> None:
        self.storage, self.objects, self.page = storage, objects, _page()
        self.service = PageIntelligenceService(
            objects=objects,
            links=storage.links,
            urls=storage.urls,
            pages=storage.page_intel,
            instance=INSTANCE,
            profile=ArchivalProfile(sample_rate=0.0),
            metadata=storage.page_metadata,
        )

    def observe(self, title: str, minutes: int, body: str = "Episode 1") -> Any:
        at = T0 + timedelta(minutes=minutes)
        html = _html(title, body)
        snap = self.objects.put(html, media_type="text/html")
        obs = page_observation(self.page, at=at, body=html, snapshot=snap, seed=uuid.uuid4().hex)
        event = event_of(PageObserved(observation=obs), Component.CRAWLER_WORKER, at=at)
        self.storage.pages.record(obs, event=event)
        self.service.process(event)
        return event

    def revisions(self) -> list[Any]:
        return self.storage.page_intel.revisions(self.page.url_id)

    def changes(self) -> list[Any]:
        return self.storage.page_metadata.changes(self.page.url_id)


@pytest.fixture
def env(storage: ScyllaStorage, object_store: S3ObjectStore) -> Env:
    return Env(storage, object_store)


def test_title_only_change_is_a_metadata_change_not_a_revision(env: Env) -> None:
    first = env.observe("Old title", 0)
    second = env.observe("New title", 10)
    revs = env.revisions()
    assert len(revs) == 1  # same normalized content: one revision, re-sighted
    (change,) = env.changes()
    assert (change.old_value, change.new_value) == ("Old title", "New title")
    assert change.revision_id == revs[0].revision_id  # linked to the page's content revision
    assert change.url_id == env.page.url_id
    assert change.observed_at == T0 + timedelta(minutes=10)
    assert str(change.observation_id) == str(second.payload.observation.observation_id)
    assert str(change.previous_observation_id) == str(first.payload.observation.observation_id)
    assert change.extractor
    assert change.normalization == revs[0].normalization


def test_first_observation_is_a_baseline_and_repeats_record_nothing(env: Env) -> None:
    env.observe("Same", 0)
    assert env.changes() == []
    assert env.storage.page_metadata.current(env.page.url_id) == (True, "Same")
    env.observe("Same", 10)
    env.observe("Same", 20)
    assert env.changes() == []  # repeated identical observation is not a change
    assert len(env.revisions()) == 1


def test_multiple_changes_keep_the_whole_history_newest_first(env: Env) -> None:
    for i, title in enumerate(["A", "B", "C", "B", "A"]):
        env.observe(title, i * 10)
    changes = env.changes()
    assert [(c.old_value, c.new_value) for c in changes] == [
        ("B", "A"),
        ("C", "B"),
        ("B", "C"),
        ("A", "B"),
    ]  # A->B seen again later would be a new fact; nothing overwritten
    assert len(env.revisions()) == 1


def test_replaying_the_same_observation_is_idempotent(env: Env) -> None:
    env.observe("A", 0)
    event = env.observe("B", 10)
    env.service.process(event)
    env.service.process(event)
    assert len(env.changes()) == 1
    assert env.storage.page_metadata.current(env.page.url_id) == (True, "B")


def test_title_change_with_a_content_change_uses_both_mechanisms(env: Env) -> None:
    env.observe("Ep 1", 0, body="Episode 1")
    old_rev = env.revisions()[0]
    env.observe("Ep 2", 10, body="Episode 2")  # genuine content change
    revs = {r.revision_id: r for r in env.revisions()}
    assert len(revs) == 2  # the existing mechanism made a new revision
    (change,) = env.changes()
    assert (change.old_value, change.new_value) == ("Ep 1", "Ep 2")
    assert change.revision_id != old_rev.revision_id  # linked to the NEW content revision
    assert change.revision_id in revs
    old = revs[old_rev.revision_id]
    assert (old.first_seen, old.last_seen) == (old_rev.first_seen, old_rev.last_seen)  # untouched


def test_older_observation_does_not_rewrite_the_baseline(env: Env) -> None:
    env.observe("Newer", 30)
    env.observe("Older", 0)  # delivered late
    assert env.storage.page_metadata.current(env.page.url_id) == (True, "Newer")
    assert env.changes() == []


def test_title_removed_and_added_are_changes(env: Env) -> None:
    env.observe("Has title", 0)
    env.observe("", 10)  # <title></title> collapses to absent
    env.observe("Back", 20)
    assert [(c.old_value, c.new_value) for c in env.changes()] == [
        (None, "Back"),
        ("Has title", None),
    ]


def test_concurrent_observers_never_move_the_baseline_back_and_keep_a_consistent_chain(
    storage: ScyllaStorage,
) -> None:
    import threading

    repo, page = storage.page_metadata, _page()
    rev, pv = _ids(page)

    def obs(i: int) -> None:
        repo.observe(
            page.url_id, f"T{i}", observed_at=T0 + timedelta(minutes=i),
            observation_id=ObservationId.new(), page_version_id=pv, revision_id=rev,
            extractor="x", normalization="n",
        )  # fmt: skip

    threads = [threading.Thread(target=obs, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert repo.current(page.url_id) == (True, "T7")  # the newest observation wins, in any order
    ch = repo.changes(page.url_id)
    olds = {c.old_value for c in ch}
    news = [c.new_value for c in ch]
    assert len(news) == len(set(news))  # one row per accepted observation
    assert "T7" in news
    assert olds <= {f"T{i}" for i in range(8)}  # every old value was a real earlier baseline


def test_stored_values_are_capped(storage: ScyllaStorage) -> None:
    repo, page = storage.page_metadata, _page()
    rev, pv = _ids(page)
    for i, title in enumerate(["short", "x" * 5000]):
        repo.observe(
            page.url_id, title, observed_at=T0 + timedelta(minutes=i),
            observation_id=ObservationId.new(), page_version_id=pv, revision_id=rev,
            extractor="x", normalization="n",
        )  # fmt: skip
    (c,) = repo.changes(page.url_id)
    assert len(c.new_value or "") == 1000
