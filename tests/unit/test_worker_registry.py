# ruff: noqa: PT018, E501  (compound asserts and long lines read better inline in these tests)
"""Worker registry: identity, heartbeat, expiry, recovery, shutdown, listing (in-memory Redis stand-in, fake clock)."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

import pytest
import redis

from crawler2.core.configuration import WorkerRole
from crawler2.core.identity import WorkerIdentity
from crawler2.core.worker_registry import (
    ProcessBeat,
    TotalsFlusher,
    WorkerHeartbeat,
    WorkerInfo,
    WorkerRegistry,
    WorkerSnapshot,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class FakeRedis:
    """The few commands the registry uses, with key expiry driven by the fake clock."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.hashes: dict[str, dict[str, str]] = {}
        self.zsets: dict[str, dict[str, float]] = defaultdict(dict)
        self.expires: dict[str, float] = {}
        self.down = False
        self.commands: set[str] = set()

    def _alive(self, key: str) -> bool:
        exp = self.expires.get(key)
        if exp is not None and self.clock.now >= exp:
            self.hashes.pop(key, None)
            self.zsets.pop(key, None)
            self.expires.pop(key, None)
        return key in self.hashes or key in self.zsets

    def _check(self, cmd: str) -> None:
        if self.down:
            raise redis.ConnectionError("down")
        self.commands.add(cmd)

    def pipeline(self, transaction: bool = True) -> FakePipe:
        return FakePipe(self)

    def zrangebyscore(self, key: str, lo: Any, hi: float) -> list[str]:
        self._check("zrangebyscore")
        self._alive(key)
        return [m for m, s in self.zsets.get(key, {}).items() if s <= hi]

    def hincrbyfloat(self, key: str, field: str, by: float) -> float:
        self._check("hincrbyfloat")
        h = self.hashes.setdefault(key, {})
        h[field] = str(float(h.get(field, 0)) + by)
        return float(h[field])

    def zrevrange(self, key: str, start: int, end: int, withscores: bool = False) -> list[Any]:
        self._check("zrevrange")
        self._alive(key)
        rows = sorted(self.zsets.get(key, {}).items(), key=lambda kv: -kv[1])
        return rows[start : end + 1 if end >= 0 else None]


class FakePipe:
    def __init__(self, r: FakeRedis) -> None:
        self.r = r
        self.ops: list[Any] = []

    def hset(self, key: str, mapping: dict[str, Any]) -> None:
        self.ops.append(("hset", key, mapping))

    def expire(self, key: str, seconds: int) -> None:
        self.ops.append(("expire", key, seconds))

    def zadd(self, key: str, mapping: dict[str, float]) -> None:
        self.ops.append(("zadd", key, mapping))

    def zrem(self, key: str, member: str) -> None:
        self.ops.append(("zrem", key, member))

    def delete(self, key: str) -> None:
        self.ops.append(("delete", key))

    def hgetall(self, key: str) -> None:
        self.ops.append(("hgetall", key))

    def hincrbyfloat(self, key: str, field: str, by: float) -> None:
        self.ops.append(("hincrbyfloat", key, field, by))

    def execute(self) -> list[Any]:
        out: list[Any] = []
        for op, key, *rest in self.ops:
            self.r._check(op)
            self.r._alive(key)
            if op == "hset":
                self.r.hashes.setdefault(key, {}).update({k: str(v) for k, v in rest[0].items()})
            elif op == "expire":
                self.r.expires[key] = self.r.clock.now + rest[0]
            elif op == "zadd":
                self.r.zsets[key].update(rest[0])
            elif op == "zrem":
                self.r.zsets[key].pop(rest[0], None)
            elif op == "delete":
                self.r.hashes.pop(key, None)
            elif op == "hincrbyfloat":
                out.append(self.r.hincrbyfloat(key, rest[0], rest[1]))
            elif op == "hgetall":
                out.append(dict(self.r.hashes.get(key, {})))
            if op not in ("hgetall", "hincrbyfloat"):
                out.append(None)
        return out


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def fake(clock: Clock) -> FakeRedis:
    return FakeRedis(clock)


@pytest.fixture
def reg(fake: FakeRedis, clock: Clock) -> WorkerRegistry:
    return WorkerRegistry(fake, namespace="t", ttl_s=30, retention_s=300, clock=clock)


def info(host: str = "h1", role: WorkerRole = WorkerRole.HTTP, pid: int = 10) -> WorkerInfo:
    ident = WorkerIdentity.create(host, role, pid=pid)
    return WorkerInfo(
        ident,
        environment="dev",
        started_at=1_799_999_000.0,
        capabilities=("queue:http",),
        concurrency=4,
    )


def test_registration_exposes_the_control_center_fields(reg: WorkerRegistry) -> None:
    w = info()
    reg.beat(w, WorkerSnapshot("busy", in_flight=2, claims=7, runtime_state="ready"))
    (item,) = reg.list()["items"]
    assert item["worker_id"] == str(w.identity)
    assert item["worker_type"] == "http" and item["host_id"] == "h1"
    assert item["service_instance_id"] == w.identity.instance_id
    assert item["environment"] == "dev" and item["status"] == "busy"
    assert item["current_task"] == {"in_flight": 2} and item["claims"] == 7
    assert item["capabilities"] == ["queue:http"] and item["concurrency"] == 4
    assert item["started_at"] == "2027-01-15T07:43:20+00:00"
    assert item["last_heartbeat"] and item["heartbeat_age_s"] == 0.0


def test_listing_exposes_no_secret_like_fields(reg: WorkerRegistry) -> None:
    reg.beat(info(), WorkerSnapshot("idle"))
    (item,) = reg.list()["items"]
    assert not {k for k in item if any(s in k for s in ("password", "secret", "token", "key"))}


def test_heartbeat_updates_status_and_time(reg: WorkerRegistry, clock: Clock) -> None:
    w = info()
    reg.beat(w, WorkerSnapshot("idle"))
    first = reg.list()["items"][0]["last_heartbeat"]
    clock.now += 10
    reg.beat(w, WorkerSnapshot("draining"))
    (item,) = reg.list()["items"]
    assert item["status"] == "draining" and item["last_heartbeat"] != first
    assert reg.list()["total"] == 1  # same identity, one record


def test_multiple_workers_hosts_types_and_filters(reg: WorkerRegistry) -> None:
    ws = [
        info("h1", WorkerRole.HTTP, 1),
        info("h1", WorkerRole.HTTP, 2),  # two workers of one type on one host
        info("h1", WorkerRole.BROWSER, 3),
        info("h2", WorkerRole.HTTP, 1),  # same pid on another host
        info("h2", WorkerRole.MEDIA_PROBE, 4),
    ]
    for i, w in enumerate(ws):
        reg.beat(w, WorkerSnapshot("busy" if i % 2 else "idle"))
    assert len({str(w.identity) for w in ws}) == 5
    out = reg.list()
    assert out["total"] == 5 and sum(out["by_status"].values()) == 5
    assert reg.list(host_id="h1")["total"] == 3
    assert reg.list(worker_type="http")["total"] == 3
    assert reg.list(host_id="h2", worker_type="http")["total"] == 1
    assert reg.list(status="busy")["total"] == 2
    page = reg.list(limit=2, offset=2)
    assert len(page["items"]) == 2 and page["total"] == 5
    assert reg.list(limit=2, offset=4)["items"][0]["worker_id"] not in {
        i["worker_id"] for i in page["items"]
    }


def test_unexpected_termination_goes_offline_then_disappears(
    reg: WorkerRegistry, clock: Clock, fake: FakeRedis
) -> None:
    w = info()
    reg.beat(w, WorkerSnapshot("busy", in_flight=1))
    clock.now += 31  # missed beats beyond the ttl: the record has expired by itself
    (item,) = reg.list()["items"]
    assert item["status"] == "offline" and item["reported_status"] is None
    clock.now += 280  # past retention
    assert reg.list()["total"] == 0
    # the index key itself also expires; a dead fleet leaves nothing behind
    clock.now += 600
    assert reg.list()["total"] == 0 and not fake._alive("t:fr:wk:idx")


def test_recovery_after_expiry(reg: WorkerRegistry, clock: Clock) -> None:
    w = info()
    reg.beat(w, WorkerSnapshot("idle"))
    clock.now += 100
    assert reg.list()["items"][0]["status"] == "offline"
    reg.beat(w, WorkerSnapshot("idle"))  # worker came back: next beat rewrites the whole record
    assert reg.list()["items"][0]["status"] == "idle"


def test_prune_removes_only_entries_past_retention(reg: WorkerRegistry, clock: Clock) -> None:
    old, new = info(pid=1), info(pid=2)
    reg.beat(old, WorkerSnapshot("idle"))
    clock.now += 400
    reg.beat(new, WorkerSnapshot("idle"))
    assert reg.prune() == 1
    assert [i["worker_id"] for i in reg.list()["items"]] == [str(new.identity)]


def test_only_acl_covered_commands_are_used(reg: WorkerRegistry, fake: FakeRedis) -> None:
    w = info()
    reg.beat(w, WorkerSnapshot("idle"))
    reg.list()
    reg.prune()
    reg.deregister(w.worker_id)
    allowed = {"hset", "expire", "zadd", "zrem", "zrangebyscore", "delete", "hgetall", "zrevrange"}
    assert fake.commands <= allowed


def test_snapshot_rejects_unreportable_status() -> None:
    with pytest.raises(ValueError, match="not reportable"):
        WorkerSnapshot("offline")  # offline is derived, never reported
    with pytest.raises(ValueError, match="not reportable"):
        WorkerSnapshot("whatever")


def test_foreign_index_entry_is_shown_as_unknown_not_trusted(
    reg: WorkerRegistry, fake: FakeRedis, clock: Clock
) -> None:
    fake.zsets["t:fr:wk:idx"]["not-an-identity"] = clock.now
    (item,) = reg.list()["items"]
    assert item["worker_type"] == "unknown" and item["status"] == "offline"


def test_redis_unavailable_propagates_from_the_reader(reg: WorkerRegistry, fake: FakeRedis) -> None:
    fake.down = True
    with pytest.raises(redis.RedisError):
        reg.list()


def test_registry_rejects_inconsistent_windows(fake: FakeRedis) -> None:
    with pytest.raises(ValueError, match="ttl_s"):
        WorkerRegistry(fake, namespace="t", ttl_s=60, retention_s=30)
    reg = WorkerRegistry(fake, namespace="t", ttl_s=30, retention_s=300)
    with pytest.raises(ValueError, match="interval_s"):
        WorkerHeartbeat(reg, info(), lambda: WorkerSnapshot("idle"), interval_s=20)


def test_heartbeat_survives_an_outage_and_recovers(
    reg: WorkerRegistry, fake: FakeRedis, clock: Clock
) -> None:
    async def go() -> None:
        hb = WorkerHeartbeat(reg, info(), lambda: WorkerSnapshot("idle"), interval_s=1)
        assert await hb.beat_once()
        fake.down = True
        assert not await hb.beat_once()  # logged, never raised
        assert not await hb.beat_once()
        fake.down = False
        clock.now += 5
        assert await hb.beat_once()
        assert reg.list()["items"][0]["status"] == "idle"

    asyncio.run(go())


def test_graceful_shutdown_deregisters(reg: WorkerRegistry) -> None:
    async def go() -> None:
        w = info()
        hb = WorkerHeartbeat(reg, w, lambda: WorkerSnapshot("idle"), interval_s=0.05)
        task = asyncio.create_task(hb.run())
        for _ in range(50):
            await asyncio.sleep(0.02)
            if reg.list()["total"]:
                break
        assert reg.list()["total"] == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert reg.list()["total"] == 0  # gone at once, not lingering as offline

    asyncio.run(go())


def test_shutdown_with_redis_down_does_not_hang_or_raise(
    reg: WorkerRegistry, fake: FakeRedis
) -> None:
    async def go() -> None:
        hb = WorkerHeartbeat(reg, info(), lambda: WorkerSnapshot("idle"), interval_s=0.05)
        task = asyncio.create_task(hb.run())
        await asyncio.sleep(0.1)
        fake.down = True
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)

    asyncio.run(go())


# --- ops backend: workers + failure statistics -----------------------------------------------------


def test_backend_workers_unavailable_maps_to_503(reg: WorkerRegistry, fake: FakeRedis) -> None:
    from crawler2.core.configuration.settings import StrictSettings
    from crawler2.ops_api.redis_backend import RedisOpsBackend
    from crawler2.ops_api.server import OpsError

    backend = RedisOpsBackend(object(), strict=StrictSettings(), registry=reg)  # type: ignore[arg-type]
    reg.beat(info(), WorkerSnapshot("idle"))
    assert backend.workers(None, None, None, 10, 0)["total"] == 1
    fake.down = True
    with pytest.raises(OpsError) as exc:
        backend.workers(None, None, None, 10, 0)
    assert exc.value.status == 503 and "down" not in exc.value.message
    unconfigured = RedisOpsBackend(object(), strict=StrictSettings())  # type: ignore[arg-type]
    with pytest.raises(OpsError) as exc2:
        unconfigured.workers(None, None, None, 10, 0)
    assert exc2.value.status == 501


class _Stats:
    dead_letters = 3
    counters = {"completed": 90, "exhausted": 10, "retried": 25, "rejected": 999}  # noqa: RUF012


class _FakeFrontier:
    def stats(self) -> _Stats:
        return _Stats()

    def dead_letters(self, limit: int) -> list[dict[str, str]]:
        return [{"rsn": "timeout"}, {"rsn": "timeout"}, {"rsn": "x" * 300}]


def test_failures_stats_reports_only_what_the_frontier_counts() -> None:
    from crawler2.core.configuration.settings import StrictSettings
    from crawler2.ops_api.redis_backend import RedisOpsBackend

    out = RedisOpsBackend(_FakeFrontier(), strict=StrictSettings()).failures_stats()  # type: ignore[arg-type]
    assert out["counters"]["retried"] == 25
    assert out["counters"]["exhausted"] == 10
    assert out["counters"]["dead"] == 0  # absent counter is 0, not invented
    assert "rejected" not in out["counters"]  # admission rejections are not failures
    assert out["exhausted_share_of_finished"] == 0.1
    assert out["dead_letters"]["current"] == 3
    assert out["dead_letters"]["by_reason_in_sample"]["timeout"] == 2
    assert all(len(k) <= 80 for k in out["dead_letters"]["by_reason_in_sample"])


def test_failures_stats_share_is_none_without_finished_tasks() -> None:
    from crawler2.core.configuration.settings import StrictSettings
    from crawler2.ops_api.redis_backend import RedisOpsBackend

    class Empty(_FakeFrontier):
        def stats(self) -> _Stats:
            s = _Stats()
            s.counters = {}
            return s

    out = RedisOpsBackend(Empty(), strict=StrictSettings()).failures_stats()  # type: ignore[arg-type]
    assert out["exhausted_share_of_finished"] is None


@pytest.mark.parametrize(
    ("state", "tasks", "stopping", "expected"),
    [
        ("starting", 0, False, "online"),
        ("ready", 0, False, "idle"),
        ("ready", 2, False, "busy"),
        ("degraded", 1, False, "busy"),
        ("overloaded", 1, False, "unhealthy"),
        ("unavailable", 0, False, "unhealthy"),
        ("offline", 0, False, "unhealthy"),
        ("ready", 1, True, "draining"),
        ("draining", 1, False, "draining"),
        ("stopped", 0, False, "draining"),
    ],
)
def test_runtime_snapshot_status_mapping(
    state: str, tasks: int, stopping: bool, expected: str
) -> None:
    from crawler2.crawlers.runtime import WorkerRuntime, WorkerState

    rt = WorkerRuntime.__new__(WorkerRuntime)
    rt._state = WorkerState(state)
    rt._tasks = set(range(tasks))  # type: ignore[arg-type]
    rt._stopping = asyncio.Event()
    if stopping:
        rt._stopping.set()
    from crawler2.crawlers.runtime import RuntimeStats

    rt.stats = RuntimeStats()
    snap = rt.snapshot()
    assert snap.status == expected
    assert snap.in_flight == tasks


def test_process_beat_reports_busy_while_counters_move_then_idle(reg: WorkerRegistry, clock: Clock) -> None:
    from prometheus_client import CollectorRegistry, Counter

    mreg = CollectorRegistry()
    done = Counter("things_done", "things", registry=mreg)
    ident = WorkerIdentity.create("h1", WorkerRole.EXTRACTION, pid=7)
    beat = ProcessBeat(reg, WorkerInfo(ident, environment="dev", started_at=1.0, capabilities=("role:extract",)), mreg, window_s=30, clock=clock)
    assert beat.beat_once() and reg.list()["items"][0]["status"] == "idle"  # first sample: no movement known yet
    done.inc(3)
    clock.now += 10
    beat.beat_once()
    row = reg.list()["items"][0]
    assert row["status"] == "busy" and row["claims"] == 3 and "role:extract" in row["capabilities"]
    clock.now += 31  # no new work for longer than the window
    beat.beat_once()
    assert reg.list()["items"][0]["status"] == "idle"


def test_process_beat_never_raises_when_redis_is_down(reg: WorkerRegistry, fake: FakeRedis, clock: Clock) -> None:
    from prometheus_client import CollectorRegistry

    ident = WorkerIdentity.create("h1", WorkerRole.FINALIZER, pid=8)
    beat = ProcessBeat(reg, WorkerInfo(ident, environment="dev", started_at=1.0), CollectorRegistry(), clock=clock)
    fake.down = True
    assert beat.beat_once() is False


def test_totals_are_durable_deltas_labelled_and_survive_a_failed_flush(fake: FakeRedis) -> None:
    from prometheus_client import CollectorRegistry, Counter

    mreg = CollectorRegistry()
    pages = Counter("p5_pages", "pages", ["result"], registry=mreg)
    flush = TotalsFlusher(fake, "ns", mreg)
    pages.labels("ok").inc(4)
    pages.labels("failed").inc()
    assert flush.flush_once()
    tot = fake.hashes["ns:fr:tot"]
    assert float(tot["p5_pages_total|result=ok"]) == 4 and float(tot["p5_pages_total|result=failed"]) == 1
    pages.labels("ok").inc(2)
    fake.down = True
    assert flush.flush_once() is False  # kept, not lost
    fake.down = False
    assert flush.flush_once()
    assert float(fake.hashes["ns:fr:tot"]["p5_pages_total|result=ok"]) == 6  # the failed attempt neither lost nor double-counted
    assert flush.flush_once() and float(fake.hashes["ns:fr:tot"]["p5_pages_total|result=ok"]) == 6
    restarted = TotalsFlusher(fake, "ns", CollectorRegistry())  # a restarted process starts from zero and only adds
    Counter("p5_pages", "pages", ["result"], registry=restarted._mreg).labels("ok").inc(1)
    assert restarted.flush_once() and float(fake.hashes["ns:fr:tot"]["p5_pages_total|result=ok"]) == 7


def test_totals_cap_the_number_of_series(fake: FakeRedis) -> None:
    from prometheus_client import CollectorRegistry, Counter

    mreg = CollectorRegistry()
    c = Counter("many", "x", ["k"], registry=mreg)
    for i in range(TotalsFlusher.MAX_SERIES + 20):
        c.labels(str(i)).inc()
    assert TotalsFlusher(fake, "ns", mreg).flush_once()
    assert len(fake.hashes["ns:fr:tot"]) == TotalsFlusher.MAX_SERIES
