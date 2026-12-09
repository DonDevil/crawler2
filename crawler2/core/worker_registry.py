# ruff: noqa: E501  (long prose in docstrings, as in ops_api/redis_backend.py)
"""Worker registry: who is running, where, and is it alive (feeds ``GET /v1/workers``).

Extends the existing worker identity (``WorkerIdentity``: ``host:role:pid:instance``) with a liveness record in the
frontier's Redis namespace; it is not a second management system and it never influences claiming.

Layout, all under ``{namespace}:fr:wk:`` so the existing ``crawler2`` (read/write) and ``ops`` (read-only) ACL users
already cover it - only commands those users already hold are used (``hset expire zadd zrem zrangebyscore del
hgetall zrevrange multi exec``):

* ``i:{worker_id}``  HASH, one per worker, ``EXPIRE ttl_s`` refreshed by every heartbeat (a crashed worker vanishes
  by itself; nothing needs to clean up after it).
* ``idx``            ZSET ``worker_id -> last heartbeat (epoch s)``; the key itself expires ``2 * retention_s`` after
  the last heartbeat anywhere, so even a fleet that died completely leaves nothing behind. Live workers prune
  entries older than ``retention_s`` while they heartbeat.

Reading derives ``offline``: a worker whose last heartbeat is older than ``ttl_s`` but newer than ``retention_s`` is
listed as ``offline`` (so an unexpected termination is visible for a few minutes); older ones are not listed.
A graceful shutdown deregisters immediately (the worker disappears rather than lingering as ``offline``).

Statuses a worker may report: ``online`` (alive, activity unknown), ``idle``, ``busy``, ``draining``, ``unhealthy``.
``offline`` is only ever derived from a missing heartbeat, never reported.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from crawler2.core.identity import WorkerIdentity
from crawler2.core.observability import get_logger

log = get_logger("worker.registry")

REPORTABLE = frozenset({"online", "idle", "busy", "draining", "unhealthy"})
STATUSES = REPORTABLE | {"offline"}
DEFAULT_INTERVAL_S = 10.0
DEFAULT_TTL_S = 30.0  # three missed beats
DEFAULT_RETENTION_S = 300.0
MAX_LISTED = 1000  # hard bound on index entries read per request


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class WorkerSnapshot:
    """What a worker knows about itself at a heartbeat."""

    status: str
    in_flight: int | None = None
    claims: int | None = None
    runtime_state: str | None = None

    def __post_init__(self) -> None:
        if self.status not in REPORTABLE:
            raise ValueError(f"status {self.status!r} is not reportable")


@dataclass(frozen=True, slots=True)
class WorkerInfo:
    """Static facts about a worker, fixed for its lifetime."""

    identity: WorkerIdentity
    environment: str
    started_at: float
    capabilities: tuple[str, ...] = field(default=())
    concurrency: int | None = None

    @property
    def worker_id(self) -> str:
        return str(self.identity)


class WorkerRegistry:
    def __init__(
        self,
        client: Any,
        *,
        namespace: str,
        ttl_s: float = DEFAULT_TTL_S,
        retention_s: float = DEFAULT_RETENTION_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if ttl_s <= 0 or retention_s < ttl_s:
            raise ValueError("need 0 < ttl_s <= retention_s")
        self._r = client
        self._prefix = f"{namespace}:fr:wk:"
        self._ttl = ttl_s
        self._retention = retention_s
        self._clock = clock

    @property
    def ttl_s(self) -> float:
        return self._ttl

    def _key(self, worker_id: str) -> str:
        return f"{self._prefix}i:{worker_id}"

    @property
    def _idx(self) -> str:
        return f"{self._prefix}idx"

    # -- writer side (workers) -----------------------------------------------

    def beat(self, info: WorkerInfo, snap: WorkerSnapshot) -> None:
        """Write the full record and refresh liveness in one transaction. Idempotent; safe to repeat after an outage."""
        now = self._clock()
        ident = info.identity
        fields: dict[str, str | int | float] = {
            "worker_id": info.worker_id,
            "worker_type": ident.role.value,
            "host_id": ident.host_id,
            "service_instance_id": ident.instance_id,
            "pid": ident.pid,
            "environment": info.environment,
            "started_at": _iso(info.started_at),
            "last_heartbeat": _iso(now),
            "status": snap.status,
            "capabilities": ",".join(info.capabilities),
        }
        for name, value in (
            ("concurrency", info.concurrency),
            ("in_flight", snap.in_flight),
            ("claims", snap.claims),
            ("runtime_state", snap.runtime_state),
        ):
            if value is not None:
                fields[name] = value
        pipe = self._r.pipeline(transaction=True)
        pipe.hset(self._key(info.worker_id), mapping=fields)
        pipe.expire(self._key(info.worker_id), max(1, int(self._ttl)))
        pipe.zadd(self._idx, {info.worker_id: now})
        pipe.expire(self._idx, max(1, int(2 * self._retention)))
        pipe.execute()

    def deregister(self, worker_id: str) -> None:
        pipe = self._r.pipeline(transaction=True)
        pipe.zrem(self._idx, worker_id)
        pipe.delete(self._key(worker_id))
        pipe.execute()

    def prune(self) -> int:
        """Drop index entries (and any record) past retention. Returns how many were dropped."""
        stale = self._r.zrangebyscore(self._idx, "-inf", self._clock() - self._retention)
        for worker_id in stale:
            self.deregister(worker_id)
        return len(stale)

    # -- reader side (ops API; read-only commands) ---------------------------

    def list(
        self,
        *,
        status: str | None = None,
        worker_type: str | None = None,
        host_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        now = self._clock()
        rows = self._r.zrevrange(self._idx, 0, MAX_LISTED - 1, withscores=True)
        rows = [(w, s) for w, s in rows if now - s <= self._retention]
        pipe = self._r.pipeline(transaction=True)
        for worker_id, _ in rows:
            pipe.hgetall(self._key(worker_id))
        records = pipe.execute()
        items: list[dict[str, Any]] = []
        for (worker_id, seen), rec in zip(rows, records, strict=True):
            item = self._present(worker_id, seen, rec, now)
            if status and item["status"] != status:
                continue
            if worker_type and item["worker_type"] != worker_type:
                continue
            if host_id and item["host_id"] != host_id:
                continue
            items.append(item)
        items.sort(key=lambda i: (i["host_id"], i["worker_type"], i["worker_id"]))
        by_status: dict[str, int] = {}
        for item in items:
            by_status[item["status"]] = by_status.get(item["status"], 0) + 1
        return {
            "items": items[offset : offset + limit],
            "total": len(items),
            "limit": limit,
            "offset": offset,
            "by_status": dict(sorted(by_status.items())),
            "heartbeat_ttl_s": self._ttl,
            "retention_s": self._retention,
            "as_of": _iso(now),
            "truncated": len(rows) >= MAX_LISTED,
        }

    def _present(
        self, worker_id: str, seen: float, rec: Mapping[str, str], now: float
    ) -> dict[str, Any]:
        expired = now - seen > self._ttl or not rec
        try:
            ident = WorkerIdentity.parse(worker_id)
            worker_type, host_id, instance = ident.role.value, ident.host_id, ident.instance_id
        except (
            ValueError
        ):  # an index entry that is not a valid identity is shown as unknown, never trusted
            worker_type = host_id = instance = "unknown"
        in_flight = rec.get("in_flight")
        return {
            "worker_id": worker_id,
            "worker_type": worker_type,
            "host_id": host_id,
            "environment": rec.get("environment"),
            "service_instance_id": instance,
            "started_at": rec.get("started_at"),
            "last_heartbeat": _iso(seen),
            "heartbeat_age_s": round(max(0.0, now - seen), 1),
            "status": "offline" if expired else rec.get("status", "online"),
            "reported_status": rec.get("status"),
            "runtime_state": rec.get("runtime_state"),
            "current_task": None if in_flight is None else {"in_flight": int(in_flight)},
            "claims": int(rec["claims"]) if "claims" in rec else None,
            "concurrency": int(rec["concurrency"]) if "concurrency" in rec else None,
            "capabilities": [c for c in rec.get("capabilities", "").split(",") if c],
            "pid": int(rec["pid"]) if "pid" in rec else None,
        }


class WorkerHeartbeat:
    """Periodic heartbeat for one worker; survives Redis outages and deregisters on shutdown."""

    def __init__(
        self,
        registry: WorkerRegistry,
        info: WorkerInfo,
        snapshot: Callable[[], WorkerSnapshot],
        *,
        interval_s: float = DEFAULT_INTERVAL_S,
    ) -> None:
        if interval_s <= 0 or interval_s * 2 >= registry.ttl_s:
            raise ValueError(
                "interval_s must be well below the registry ttl (at least two beats per ttl)"
            )
        self._registry = registry
        self._info = info
        self._snapshot = snapshot
        self._interval = interval_s
        self._failing = False

    async def beat_once(self) -> bool:
        """One heartbeat; returns False (and logs once per outage) when Redis is unreachable."""
        try:
            await asyncio.to_thread(self._registry.beat, self._info, self._snapshot())
        except Exception as exc:  # noqa: BLE001 - a heartbeat must never take a worker down
            if not self._failing:
                log.warning(
                    "heartbeat_failed", worker=self._info.worker_id, error=type(exc).__name__
                )
            self._failing = True
            return False
        if self._failing:
            log.info("heartbeat_recovered", worker=self._info.worker_id)
        self._failing = False
        return True

    async def run(self) -> None:
        """Beat until cancelled; prune stale peers occasionally; deregister on the way out."""
        beats = 0
        try:
            while True:
                if await self.beat_once() and beats % 6 == 0:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(self._registry.prune)
                beats += 1
                await asyncio.sleep(self._interval * random.uniform(0.9, 1.1))  # noqa: S311 - jitter only
        finally:
            with contextlib.suppress(Exception):
                await asyncio.shield(
                    asyncio.to_thread(self._registry.deregister, self._info.worker_id)
                )


# ---- registration of the non-crawl roles (admit, extract, relay, media, intelligence, evidence) ------------------------------------
# These processes have their own loops; instead of touching each one, the registration reads the progress they already publish as Prometheus
# counters: a role whose counters moved in the last ``window_s`` seconds reports ``busy``, otherwise ``idle``. ``claims`` carries the cumulative
# counter total, and the exact role travels in ``capabilities`` (``role:<label>``) because the identity enum is shared with host roles.
_LABEL_ROLE = {
    "admit": "discovery", "extract": "extraction", "relay": "finalizer", "resolve": "media_probe", "probe": "media_probe", "hash": "media_probe",
    "representations": "media_probe", "intel": "intelligence", "feedback": "intelligence", "evidence-collect": "finalizer",
}


def _counter_total(registry: Any) -> float:
    total = 0.0
    for metric in registry.collect():
        if metric.type != "counter":
            continue
        for s in metric.samples:
            if s.name.endswith("_total") and "heartbeat" not in s.name:
                total += s.value
    return total


class TotalsFlusher:
    """Mirrors the process's Prometheus counters into the durable hash ``{namespace}:fr:tot`` as deltas (``HINCRBY``), so totals survive restarts and stay
    readable after every service has stopped. Field name: ``<counter>_total|label=value,...``. At most ``MAX_SERIES`` series per process (cardinality guard);
    a flush that fails keeps its deltas and retries on the next call, so nothing is double-counted or silently dropped."""

    MAX_SERIES = 64

    def __init__(self, client: Any, namespace: str, metrics_registry: Any) -> None:
        self._r, self._key, self._mreg = client, f"{namespace}:fr:tot", metrics_registry
        self._sent: dict[str, float] = {}

    def _series(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for metric in self._mreg.collect():
            if metric.type != "counter":
                continue
            for smp in metric.samples:
                if not smp.name.endswith("_total") or "heartbeat" in smp.name:
                    continue
                labels = ",".join(f"{k}={v}" for k, v in sorted(smp.labels.items()))
                out[f"{smp.name}|{labels}"[:200]] = smp.value
        return out

    def flush_once(self) -> bool:
        cur = self._series()
        deltas = {}
        for name, value in cur.items():
            if name not in self._sent and len(self._sent) + len(deltas) >= self.MAX_SERIES:
                continue
            d = value - self._sent.get(name, 0.0)
            if d > 0:
                deltas[name] = d
        if not deltas:
            return True
        try:
            pipe = self._r.pipeline(transaction=False)
            for name, d in deltas.items():
                pipe.hincrbyfloat(self._key, name, d)
            pipe.execute()
        except Exception:  # noqa: BLE001 - totals are best effort and must never take a role down
            return False
        for name in deltas:
            self._sent[name] = cur[name]
        return True


class ProcessBeat:
    """Daemon-thread heartbeat for a non-crawl role. Never raises into the role; a Redis outage only means the record is missing until it returns."""

    def __init__(self, registry: WorkerRegistry, info: WorkerInfo, metrics_registry: Any, *, interval_s: float = DEFAULT_INTERVAL_S,
                 window_s: float = 30.0, clock: Callable[[], float] = time.time, totals: TotalsFlusher | None = None) -> None:
        self._registry, self._info, self._mreg, self._totals = registry, info, metrics_registry, totals
        self._interval, self._window, self._clock = interval_s, window_s, clock
        self._total: float | None = None
        self._moved_at: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def snapshot(self) -> WorkerSnapshot:
        now = self._clock()
        total = _counter_total(self._mreg)
        if self._total is not None and total != self._total:
            self._moved_at = now
        self._total = total
        busy = self._moved_at is not None and now - self._moved_at <= self._window
        return WorkerSnapshot(status="busy" if busy else "idle", claims=int(total))

    def beat_once(self) -> bool:
        if self._totals is not None:
            self._totals.flush_once()
        try:
            self._registry.beat(self._info, self.snapshot())
        except Exception:  # noqa: BLE001 - a heartbeat must never take a role down
            return False
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            self.beat_once()
            self._stop.wait(self._interval * random.uniform(0.9, 1.1))  # noqa: S311 - jitter only
        with contextlib.suppress(Exception):
            if self._totals is not None:
                self._totals.flush_once()  # the last deltas before a graceful stop
            self._registry.deregister(self._info.worker_id)

    def start(self) -> ProcessBeat:
        self._thread = threading.Thread(target=self._run, name=f"beat-{self._info.worker_id}", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)


def start_process_beat(settings: Any, metrics: Any, label: str) -> ProcessBeat | None:
    """Register this process in the worker registry (best effort). Returns None when registration is impossible; the role keeps running either way."""
    try:
        from crawler2.core.configuration import WorkerRole
        from crawler2.frontier.redis.frontier import connect_redis

        ident = WorkerIdentity.create(settings.host_id, WorkerRole(_LABEL_ROLE[label]))
        client = connect_redis(settings.redis)
        reg = WorkerRegistry(client, namespace=settings.redis.namespace)
        info = WorkerInfo(ident, environment=settings.environment.value, started_at=time.time(), capabilities=(f"role:{label}",))
        return ProcessBeat(reg, info, metrics.registry, totals=TotalsFlusher(client, settings.redis.namespace, metrics.registry)).start()
    except Exception as exc:  # noqa: BLE001
        log.warning("process_beat_unavailable", role=label, error=type(exc).__name__)
        return None


def start_totals_flusher(settings: Any, metrics: Any, *, interval_s: float = DEFAULT_INTERVAL_S) -> threading.Event | None:
    """Durable totals for a crawl pool (which already has its own registry heartbeat): flush counter deltas every ``interval_s`` on a daemon thread.
    Returns the stop event (set it for a final flush), or None when Redis is not usable."""
    try:
        from crawler2.frontier.redis.frontier import connect_redis

        flusher = TotalsFlusher(connect_redis(settings.redis), settings.redis.namespace, metrics.registry)
    except Exception as exc:  # noqa: BLE001
        log.warning("totals_unavailable", error=type(exc).__name__)
        return None
    stop = threading.Event()

    def run() -> None:
        while not stop.wait(interval_s):
            flusher.flush_once()
        flusher.flush_once()

    threading.Thread(target=run, name="totals-flusher", daemon=True).start()
    return stop
