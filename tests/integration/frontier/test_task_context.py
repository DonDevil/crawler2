"""Phase 3B: per-task context (strict-navigation provenance) through the real Redis lifecycle.

Admit -> claim -> fail/defer (with updated context) -> retry -> crash recovery -> complete.
Isolated namespace on the test db (see conftest); never the production keyspace.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from crawler2.core.configuration import ExecutionQueue as Q
from crawler2.crawlers.policy import LinkClass, Provenance, link_id_for
from crawler2.frontier import Admission, AdmitOutcome, FailOutcome, TaskContext
from crawler2.frontier.redis import RedisFrontier
from tests.integration.frontier.conftest import Clock, url

pytestmark = pytest.mark.integration

PAGE = "https://site.test/movie/1"


def prov(link_url: str, **kw: object) -> Provenance:
    return Provenance(
        link_id=link_id_for(PAGE, link_url),
        origin_page_url=PAGE,
        link_url=link_url,
        link_class=LinkClass.CANDIDATE_DOWNLOAD,
        origin_domain="site.test",
        strict_mode="external_strict",
        max_external_hops=3,
        **kw,  # type: ignore[arg-type]
    )


def adm(link_url: str, **kw: object) -> tuple[Admission, Provenance]:
    p = prov(link_url, **kw)
    return Admission(
        url(link_url.split("/")[2].split(".")[0], link_url.rsplit("/", 1)[1]),
        context=TaskContext(p.link_id, p.to_json()),
    ), p


def claim_one(f: RedisFrontier) -> object:
    c = f.claim(Q.HTTP)
    assert c is not None
    return c


def test_context_round_trips_and_claim_exposes_real_url_id(frontier: RedisFrontier) -> None:
    a, p = adm("https://site.test/dl/a")
    assert frontier.admit(a).outcome in (AdmitOutcome.READY, AdmitOutcome.SCHEDULED)
    c = frontier.claim(Q.HTTP)
    assert c is not None
    assert c.url_id == a.url.url_id
    assert c.task_id != str(c.url_id)
    assert c.context is not None
    assert Provenance.from_json(c.context) == p
    assert frontier.complete(c).value == "completed"


def test_same_url_different_links_are_distinct_tasks_but_same_link_dedups(
    frontier: RedisFrontier,
) -> None:
    shared = "https://ext.test/file"
    ref = url("ext", "file")
    a1 = Admission(ref, context=TaskContext("lnk_1", prov(shared).to_json()))
    a2 = Admission(ref, context=TaskContext("lnk_2", prov(shared, chain_id="x").to_json()))
    plain = Admission(ref)
    assert frontier.admit(a1).outcome is AdmitOutcome.READY
    assert frontier.admit(a2).outcome is AdmitOutcome.READY  # not merged with lnk_1
    assert frontier.admit(plain).outcome is AdmitOutcome.READY  # nor with the plain URL task
    assert frontier.admit(a1).outcome is AdmitOutcome.DUPLICATE  # same link: deduplicated
    assert frontier.stats().active_tasks == 3
    claimed = [frontier.claim(Q.HTTP) for _ in range(3)]
    assert all(c is not None for c in claimed)
    assert len({c.task_id for c in claimed if c}) == 3
    assert {c.url_id for c in claimed if c} == {ref.url_id}


def test_plain_tasks_are_unchanged(frontier: RedisFrontier) -> None:
    ref = url("plain", 1)
    assert frontier.admit(Admission(ref)).outcome is AdmitOutcome.READY
    c = frontier.claim(Q.HTTP)
    assert c is not None
    assert c.context is None
    assert c.task_id == str(ref.url_id)
    assert frontier.admit(Admission(ref)).outcome is AdmitOutcome.DUPLICATE


def test_fail_updates_context_and_retry_sees_consumed_hops(
    frontier: RedisFrontier, clock: Clock
) -> None:
    a, p = adm("https://site.test/dl/b")
    frontier.admit(a)
    c1 = frontier.claim(Q.HTTP)
    assert c1 is not None
    progressed = Provenance.from_json(c1.context or "")
    progressed = replace(
        progressed,
        external_hops_consumed=2,
        charged_url="https://e2.test/x",
        resume_url="https://e2.test/x",
    )
    r = frontier.fail(c1, "network_error", context=progressed.to_json())
    assert r.outcome is FailOutcome.RETRY_SCHEDULED
    assert r.retry_at is not None
    clock.advance(1000)
    c2 = frontier.claim(Q.HTTP)
    assert c2 is not None
    assert c2.attempt == 2
    assert c2.task_id == c1.task_id
    back = Provenance.from_json(c2.context or "")
    assert (back.external_hops_consumed, back.resume_url, back.link_id) == (
        2,
        "https://e2.test/x",
        p.link_id,
    )


def test_defer_without_context_keeps_stored_context(frontier: RedisFrontier, clock: Clock) -> None:
    a, p = adm("https://site.test/dl/c")
    frontier.admit(a)
    c1 = frontier.claim(Q.HTTP)
    assert c1 is not None
    frontier.defer(c1)
    clock.advance(1000)
    c2 = frontier.claim(Q.HTTP)
    assert c2 is not None
    assert Provenance.from_json(c2.context or "") == p


def test_worker_crash_recovery_keeps_last_persisted_context(
    frontier: RedisFrontier, clock: Clock
) -> None:
    a, p = adm("https://site.test/dl/d")
    frontier.admit(a)
    c1 = frontier.claim(Q.HTTP)
    assert c1 is not None
    clock.advance(frontier.lease_ttl_s + 5)  # the worker died: no heartbeat, no report
    assert frontier.recover().recovered == 1
    clock.advance(1000)
    c2 = frontier.claim(Q.HTTP)
    assert c2 is not None
    assert c2.attempt == 2
    assert Provenance.from_json(c2.context or "") == p  # same link_id, same budget state
    assert frontier.heartbeat(c1) is None  # the old owner is stale
    assert frontier.complete(c2).value == "completed"


def test_stale_fail_cannot_overwrite_context(frontier: RedisFrontier, clock: Clock) -> None:
    a, p = adm("https://site.test/dl/e")
    frontier.admit(a)
    c1 = frontier.claim(Q.HTTP)
    assert c1 is not None
    clock.advance(frontier.lease_ttl_s + 5)
    frontier.recover()
    clock.advance(1000)
    c2 = frontier.claim(Q.HTTP)
    assert c2 is not None
    assert (
        frontier.fail(c1, "late", context=prov("https://evil.test/x").to_json()).outcome.value
        == "stale"
    )
    assert Provenance.from_json(c2.context or "") == p
    assert frontier.complete(c2).value == "completed"
