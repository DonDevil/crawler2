# ruff: noqa: E501  (long prose lines in module docstring and comments, as in backend.py)
"""Redis-side operations of the operational API: frontier status, dead letters, pause/resume, strict-mode view.

Every method is one fixed ``RedisFrontier`` call (``stats``, ``dead_letters``, ``pause``, ``resume``, ``paused``) or a
read of the process settings. There is no generic Redis access, no key argument from the caller and no deletion.
The service must run under its OWN Redis ACL user (see ``deploy/secure/redis.acl.template``, user ``ops``): read access
to the frontier namespace and write access to the single ``paused`` hash, nothing else.

``workers`` reads the worker registry (``core/worker_registry``: heartbeat records under the frontier prefix); only
workers that run the heartbeat appear (the crawl pools do; other worker kinds are not yet registered). ``failures_stats``
reports the frontier's own cumulative counters and a bounded sample of the dead-letter list; it computes nothing the
frontier does not already count.
"""

from __future__ import annotations

from typing import Any

import redis

from crawler2.core.configuration import ExecutionQueue
from crawler2.core.configuration.settings import StrictSettings
from crawler2.core.observability import get_logger
from crawler2.core.worker_registry import WorkerRegistry
from crawler2.frontier.errors import FrontierUnavailableError
from crawler2.frontier.redis import RedisFrontier
from crawler2.frontier.runlimits import RunLimits, validate
from crawler2.ops_api.server import OpsError

log = get_logger("ops.redis")

# Task fields that are safe and useful to show. ``ctx`` (strict-navigation context payload) is never returned.
_DEAD_LETTER_FIELDS = ("url_id", "url", "dom", "q", "pri", "att", "rsn", "err", "adm", "cor", "job")
_ERR_MAX = 300
_DEAD_SAMPLE = 200
_REASON_MAX = 80
_REASON_TOP = 20
# Failure-related frontier counters (see ``frontier/redis/lua``): retried = scheduled for another attempt, exhausted =
# attempts used up (task dropped), dead = recovered-as-dead after lease expiry, recovered = lease expired and re-queued,
# stale = a worker reported on a lease it no longer held, anomaly = internal inconsistency detected.
_FAILURE_COUNTERS = ("retried", "exhausted", "dead", "recovered", "stale", "deferred", "anomaly")


def _unavailable() -> OpsError:
    return OpsError(503, "frontier_unavailable", "the frontier (Redis) is currently unavailable")


def _queue(name: str | None) -> ExecutionQueue | None:
    return None if name is None else ExecutionQueue(name)


class RedisOpsBackend:
    def __init__(
        self,
        frontier: RedisFrontier,
        *,
        strict: StrictSettings,
        registry: WorkerRegistry | None = None,
        run_limits: RunLimits | None = None,
    ) -> None:
        self._f = frontier
        self._run = run_limits
        self._strict = strict
        self._registry = registry

    def ready_check(self) -> None:
        """Redis readiness: an authenticated read of this service's own namespace (the ``paused`` hash).

        Proves connectivity, credentials and read permission on the frontier prefix; writes nothing.
        """
        self._f.paused()

    def frontier_status(self) -> dict[str, Any]:
        try:
            s = self._f.stats()
        except FrontierUnavailableError:
            raise _unavailable() from None
        return {
            "queues": {
                q.value: {"depth": s.depth[q], "eligible_domains": s.eligible_domains[q]}
                for q in s.depth
            },
            "scheduled": s.scheduled,
            "leased": s.leased,
            "gated_domains": s.gated_domains,
            "saturated_domains": s.saturated_domains,
            "dead_letters": s.dead_letters,
            "paused": list(s.paused),  # queue names, or "*" for all
            "counters": dict(sorted(s.counters.items())),
        }

    def dead_letters(self, limit: int) -> dict[str, Any]:
        try:
            rows = self._f.dead_letters(limit)
        except FrontierUnavailableError:
            raise _unavailable() from None
        items = []
        for row in rows:
            item = {k: row[k] for k in _DEAD_LETTER_FIELDS if k in row}
            if "err" in item:
                item["err"] = item["err"][:_ERR_MAX]
            items.append(item)
        return {"items": items, "returned": len(items), "limit": limit}

    def pause(self, queue: str | None, reason: str, actor: str) -> dict[str, Any]:
        try:
            self._f.pause(_queue(queue), reason=f"{actor}: {reason}".strip(": "))
            paused = sorted(self._f.paused())
        except FrontierUnavailableError:
            raise _unavailable() from None
        log.info("ops.pause", actor=actor, queue=queue or "*", reason=reason[:200])
        return {"paused": paused, "scope": queue or "*"}

    def resume(self, queue: str | None, actor: str) -> dict[str, Any]:
        try:
            self._f.resume(_queue(queue))
            paused = sorted(self._f.paused())
        except FrontierUnavailableError:
            raise _unavailable() from None
        log.info("ops.resume", actor=actor, queue=queue or "*")
        return {"paused": paused, "scope": queue or "*"}

    def _run_limits(self) -> RunLimits:
        if self._run is None:
            raise OpsError(501, "not_implemented", "run limits are not configured in this service")
        return self._run

    def _run_view(self) -> dict[str, Any]:
        st = self._run_limits().status()
        idle = False
        if st.state == "running":
            s = self._f.stats()
            idle = s.active_tasks == 0 and s.scheduled == 0 and s.leased == 0
        return st.as_dict(frontier_idle=idle)

    def run_status(self) -> dict[str, Any]:
        try:
            return self._run_view()
        except FrontierUnavailableError:
            raise _unavailable() from None

    def run_start(
        self, max_pages: int | None, runtime_minutes: int | None, actor: str
    ) -> dict[str, Any]:
        try:
            validate(max_pages, runtime_minutes)
        except ValueError as exc:
            raise OpsError(400, "bad_request", str(exc)) from None
        try:
            self._run_limits().start(max_pages=max_pages, runtime_minutes=runtime_minutes)
            out = self._run_view()
        except FrontierUnavailableError:
            raise _unavailable() from None
        log.info("ops.run_start", actor=actor, max_pages=max_pages, runtime_minutes=runtime_minutes)
        return out

    def run_clear(self, actor: str) -> dict[str, Any]:
        try:
            self._run_limits().clear()
            out = self._run_view()
        except FrontierUnavailableError:
            raise _unavailable() from None
        log.info("ops.run_clear", actor=actor)
        return out

    def config_strict(self) -> dict[str, Any]:
        """The strict-navigation policy AS CONFIGURED IN THIS SERVICE'S ENVIRONMENT. Workers read their own
        environment at start; this is not a live view of what a running worker uses."""
        return {
            "mode": self._strict.mode.value if self._strict.mode else None,
            "allowed_domains": list(self._strict.allowed_domains),
            "max_external_redirect_hops": self._strict.max_external_redirect_hops,
            "follow_review_leads": self._strict.follow_review_leads,
            "read_only": True,
            "source": "ops service environment (workers use their own; a change needs a worker restart)",
        }

    def workers(
        self,
        status: str | None,
        worker_type: str | None,
        host_id: str | None,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        if self._registry is None:
            raise OpsError(501, "not_implemented", "the worker registry is not configured")
        try:
            return self._registry.list(
                status=status, worker_type=worker_type, host_id=host_id, limit=limit, offset=offset
            )
        except redis.RedisError:
            raise _unavailable() from None

    def failures_stats(self) -> dict[str, Any]:
        """Failure figures the frontier already keeps. Counters are cumulative since the counter hash was created
        (they survive worker restarts and are not windowed); the reason breakdown is a sample, not the whole list."""
        try:
            s = self._f.stats()
            sample = self._f.dead_letters(_DEAD_SAMPLE)
        except FrontierUnavailableError:
            raise _unavailable() from None
        reasons: dict[str, int] = {}
        for row in sample:
            reason = str(row.get("rsn", "unknown"))[:_REASON_MAX] or "unknown"
            reasons[reason] = reasons.get(reason, 0) + 1
        top = dict(sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:_REASON_TOP])
        c = s.counters
        finished = c.get("completed", 0) + c.get("exhausted", 0)
        return {
            "counters": {k: c.get(k, 0) for k in _FAILURE_COUNTERS},
            "counters_note": "cumulative since the frontier statistics were created; not windowed, not reset by restarts",
            "dead_letters": {
                "current": s.dead_letters,
                "sampled": len(sample),
                "sample_limit": _DEAD_SAMPLE,
                "by_reason_in_sample": top,
            },
            "exhausted_share_of_finished": (
                round(c.get("exhausted", 0) / finished, 4) if finished else None
            ),
            "exhausted_share_definition": "exhausted / (completed + exhausted), frontier tasks only; completed means the fetch pipeline finished the task, not that the page was wanted",
        }
