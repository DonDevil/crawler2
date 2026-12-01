"""Task-level correlation id (V012): stored once at task creation, kept across every retry path."""

from __future__ import annotations

import pytest
from antipiracy_contracts.ids import CorrelationId

from crawler2.core.configuration import ExecutionQueue as Q
from crawler2.frontier import Admission, AdmitOutcome
from crawler2.frontier.redis import RedisFrontier
from tests.integration.frontier.conftest import Clock, url

pytestmark = pytest.mark.integration


def test_admit_mints_one_id_and_every_retry_path_keeps_it(
    frontier: RedisFrontier, clock: Clock
) -> None:
    frontier.admit(Admission(url("a", 1)))
    c1 = frontier.claim(Q.HTTP)
    assert c1 is not None
    assert c1.correlation_id is not None
    seen = [c1.correlation_id]
    hb = frontier.heartbeat(c1)
    assert hb is not None
    assert hb.correlation_id == c1.correlation_id
    frontier.fail(c1, "network_error")  # retry with backoff
    for step in ("defer", "crash"):
        clock.advance(1000)
        c = frontier.claim(Q.HTTP)
        assert c is not None
        seen.append(c.correlation_id)  # type: ignore[arg-type]
        if step == "defer":
            frontier.defer(c)
        else:
            clock.advance(frontier.lease_ttl_s + 5)
            assert frontier.recover().recovered == 1
    clock.advance(1000)
    last = frontier.claim(Q.HTTP)
    assert last is not None
    assert [c1.attempt, last.attempt] == [1, 3]  # a defer does not consume an attempt
    assert set(seen) == {last.correlation_id}


def test_an_explicit_id_is_used_and_a_duplicate_admission_never_replaces_it(
    frontier: RedisFrontier,
) -> None:
    first, second = CorrelationId.new(), CorrelationId.new()
    assert (
        frontier.admit(Admission(url("b", 1), correlation_id=first)).outcome is AdmitOutcome.READY
    )
    assert frontier.admit(Admission(url("b", 1), correlation_id=second)).outcome is not (
        AdmitOutcome.READY
    )
    c = frontier.claim(Q.HTTP)
    assert c is not None
    assert c.correlation_id == first


def test_distinct_tasks_get_distinct_ids(frontier: RedisFrontier) -> None:
    frontier.admit(Admission(url("c", 1)))
    frontier.admit(Admission(url("c", 2)))
    a, b = frontier.claim(Q.HTTP), frontier.claim(Q.HTTP)
    assert a is not None
    assert b is not None
    assert a.correlation_id != b.correlation_id


def test_a_legacy_task_without_a_stored_id_claims_with_none(
    frontier: RedisFrontier, redis_conn
) -> None:  # type: ignore[no-untyped-def]
    a = Admission(url("d", 1))
    frontier.admit(a)
    keys = list(redis_conn.scan_iter(f"{frontier._prefix}task:*"))
    assert len(keys) == 1
    key = keys[0]
    redis_conn.hdel(key, "cor")  # what a task admitted before this change looks like
    c = frontier.claim(Q.HTTP)
    assert c is not None
    assert c.correlation_id is None
