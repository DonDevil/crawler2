"""Operator pause (ops API): nothing new is claimed, nothing already held is disturbed."""

from __future__ import annotations

import pytest

from crawler2.core.configuration import ExecutionQueue as Q
from crawler2.frontier import Admission
from crawler2.frontier.redis import RedisFrontier
from tests.integration.frontier.conftest import url

pytestmark = pytest.mark.integration


def test_a_global_pause_stops_claims_and_resume_restores_them(frontier: RedisFrontier) -> None:
    frontier.admit(Admission(url("p", 1)))
    frontier.pause(reason="maintenance")
    assert frontier.claim(Q.HTTP) is None
    assert frontier.stats().paused == ("*",)
    assert frontier.paused() == {"*": "maintenance"}
    frontier.resume()
    claim = frontier.claim(Q.HTTP)
    assert claim is not None  # the task waited, it was not lost
    assert frontier.stats().paused == ()


def test_pausing_one_queue_leaves_the_other_running(frontier: RedisFrontier) -> None:
    frontier.admit(Admission(url("q", 1), queue=Q.HTTP))
    frontier.admit(Admission(url("q", 2), queue=Q.BROWSER))
    frontier.pause(Q.BROWSER)
    assert frontier.claim(Q.BROWSER) is None
    assert frontier.claim(Q.HTTP) is not None
    assert frontier.stats().paused == (Q.BROWSER.value,)
    frontier.resume(Q.BROWSER)
    assert frontier.claim(Q.BROWSER) is not None


def test_a_held_lease_survives_a_pause_and_finishes_normally(frontier: RedisFrontier) -> None:
    frontier.admit(Admission(url("r", 1)))
    held = frontier.claim(Q.HTTP)
    assert held is not None
    frontier.pause()
    assert frontier.heartbeat(held) is not None  # the lease is still ours
    frontier.complete(held)
    assert frontier.stats().leased == 0


def test_admission_is_not_blocked_by_a_pause(frontier: RedisFrontier) -> None:
    frontier.pause()
    result = frontier.admit(Admission(url("s", 1)))
    assert result.accepted
    assert frontier.stats().depth[Q.HTTP] == 1


def test_pause_and_resume_are_idempotent_and_resume_only_undoes_its_own_scope(
    frontier: RedisFrontier,
) -> None:
    frontier.pause(Q.HTTP)
    frontier.pause(Q.HTTP)
    frontier.pause()
    frontier.resume(Q.HTTP)
    frontier.resume(Q.HTTP)
    assert frontier.stats().paused == ("*",)  # the global pause is a separate field
    frontier.resume()
    frontier.resume()
    assert frontier.stats().paused == ()
