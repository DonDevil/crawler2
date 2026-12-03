# ruff: noqa: E501  (long prose lines in module docstring and comments, as in backend.py)
"""Redis-side operations of the operational API: frontier status, dead letters, pause/resume, strict-mode view.

Every method is one fixed ``RedisFrontier`` call (``stats``, ``dead_letters``, ``pause``, ``resume``, ``paused``) or a
read of the process settings. There is no generic Redis access, no key argument from the caller and no deletion.
The service must run under its OWN Redis ACL user (see ``deploy/secure/redis.acl.template``, user ``ops``): read access
to the frontier namespace and write access to the single ``paused`` hash, nothing else.

Not here, deliberately not faked: ``/v1/workers`` (there is no worker status store yet) and ``/v1/failures/stats``.
"""

from __future__ import annotations

from typing import Any

from crawler2.core.configuration import ExecutionQueue
from crawler2.core.configuration.settings import StrictSettings
from crawler2.core.observability import get_logger
from crawler2.frontier.errors import FrontierUnavailableError
from crawler2.frontier.redis import RedisFrontier
from crawler2.ops_api.server import OpsError

log = get_logger("ops.redis")

# Task fields that are safe and useful to show. ``ctx`` (strict-navigation context payload) is never returned.
_DEAD_LETTER_FIELDS = ("url_id", "url", "dom", "q", "pri", "att", "rsn", "err", "adm", "cor", "job")
_ERR_MAX = 300


def _unavailable() -> OpsError:
    return OpsError(503, "frontier_unavailable", "the frontier (Redis) is currently unavailable")


def _queue(name: str | None) -> ExecutionQueue | None:
    return None if name is None else ExecutionQueue(name)


class RedisOpsBackend:
    def __init__(self, frontier: RedisFrontier, *, strict: StrictSettings) -> None:
        self._f = frontier
        self._strict = strict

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

    def config_strict(self) -> dict[str, Any]:
        """The strict-navigation policy AS CONFIGURED IN THIS SERVICE'S ENVIRONMENT. Workers read their own
        environment at start; this is not a live view of what a running worker uses."""
        return {
            "mode": self._strict.mode.value if self._strict.mode else None,
            "allowed_domains": list(self._strict.allowed_domains),
            "max_external_redirect_hops": self._strict.max_external_redirect_hops,
            "read_only": True,
            "source": "ops service environment (workers use their own; a change needs a worker restart)",
        }
