# ruff: noqa: PT018  (compound asserts are intentional in this test)
"""The Redis half of the operational API against a real frontier."""

from __future__ import annotations

import pytest

from crawler2.core.configuration import ExecutionQueue as Q
from crawler2.core.configuration.settings import StrictMode, StrictSettings
from crawler2.frontier import Admission
from crawler2.frontier.redis import RedisFrontier
from crawler2.ops_api.redis_backend import RedisOpsBackend
from crawler2.ops_api.server import OpsError
from tests.integration.frontier.conftest import url

pytestmark = pytest.mark.integration


def test_status_pause_resume_and_claim_gate(frontier: RedisFrontier) -> None:
    ops = RedisOpsBackend(frontier, strict=StrictSettings())
    frontier.admit(Admission(url("o", 1)))
    status = ops.frontier_status()
    assert status["queues"]["http"]["depth"] == 1 and status["paused"] == []
    assert ops.pause("http", "deploy", "alice")["paused"] == ["http"]
    assert frontier.claim(Q.HTTP) is None
    assert ops.frontier_status()["paused"] == ["http"]
    assert "alice: deploy" in frontier.paused().values()
    assert ops.resume("http", "alice")["paused"] == []
    assert frontier.claim(Q.HTTP) is not None


def test_dead_letters_expose_only_whitelisted_fields_and_truncate_errors(
    frontier: RedisFrontier,
) -> None:
    frontier.admit(Admission(url("d", 1)))
    uid = next(iter(frontier._r.zrange(frontier._prefix + "scheduled", 0, -1)), None) or ""
    key = frontier._prefix + "dead"
    task = frontier._prefix + "task:u-test"
    frontier._r.hset(
        task,
        mapping={
            "url": "http://x.test/",
            "err": "e" * 900,
            "ctx": "SECRET-CTX",
            "tok": "lease-token",
        },
    )
    frontier._r.zadd(key, {"u-test": 1.0})
    rows = ops_rows = RedisOpsBackend(frontier, strict=StrictSettings()).dead_letters(10)["items"]
    assert uid is not None and rows[0]["url_id"] == "u-test"
    assert len(rows[0]["err"]) == 300
    assert not ({"ctx", "tok"} & set(ops_rows[0]))
    frontier._r.zrem(key, "u-test")  # leave no synthetic state for the audit fixture
    frontier._r.delete(task)


def test_strict_view_reports_configured_policy_read_only(frontier: RedisFrontier) -> None:
    strict = StrictSettings(mode=StrictMode.EXTERNAL_STRICT, allowed_domains=["a.test"])
    cfg = RedisOpsBackend(frontier, strict=strict).config_strict()
    assert (
        cfg["mode"] == "external_strict"
        and cfg["allowed_domains"] == ["a.test"]
        and cfg["read_only"]
    )


def test_unreachable_redis_is_a_503_without_details(frontier: RedisFrontier) -> None:
    import redis as r

    from crawler2.frontier.redis import RedisFrontier as F

    dead = F(
        r.Redis(host="127.0.0.1", port=1, decode_responses=True, socket_connect_timeout=0.2),
        frontier._cfg,
        namespace="x",
    )
    with pytest.raises(OpsError) as e:
        RedisOpsBackend(dead, strict=StrictSettings()).frontier_status()
    assert e.value.status == 503 and "127.0.0.1" not in e.value.message
