# ruff: noqa: E501  (long prose lines in comments and docstring, as in redis_backend.py)
"""Run limits for one crawl (one Redis namespace): a page cap, a time limit, or neither (indefinite).

The V1 crawler stops on whichever of max pages, run time or URL exhaustion comes first. This is the same
contract for the distributed crawler, kept in one small hash next to the frontier (``<ns>:fr:run``):

* ``start(max_pages, runtime_minutes)`` begins a run: the page counter restarts at 0 and the limits apply from now.
  Both ``None`` is the indefinite run: nothing stops it but URL exhaustion (or an operator pause).
* Workers add one to the counter per page fetched and look at the limits about once a second. When a limit is hit the
  run is marked ``stopped`` with the reason and the frontier is paused globally, exactly as an operator pause does:
  nothing new is claimed, leases already held finish and are recorded. The frontier contents are kept, so a later
  ``resume`` or a new ``start`` continues the same crawl. The cap can be overshot by the claims in flight at that moment.
* URL exhaustion is not stored: ``status`` reports ``exhausted`` while the run is ``running`` and the frontier holds no
  active task (the caller passes that fact in).

Time comes from Redis ``TIME`` (the distributed clock, ADR-006), never from a worker's own clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

import redis

from crawler2.frontier.errors import FrontierUnavailableError
from crawler2.frontier.redis import RedisFrontier

MAX_PAGES_LIMIT = 100_000_000
MAX_RUNTIME_MINUTES = 60 * 24 * 365
PAUSE_PREFIX = "run_limit:"


@dataclass(frozen=True)
class RunStatus:
    state: str  # none | running | stopped
    max_pages: int | None
    runtime_minutes: int | None
    pages: int
    started_at: float | None
    deadline: float | None
    stopped_reason: str | None  # max_pages | time_limit
    stopped_at: float | None
    seconds_left: float | None

    def as_dict(self, *, frontier_idle: bool = False) -> dict[str, Any]:
        out = {
            "state": self.state,
            "max_pages": self.max_pages,
            "runtime_minutes": self.runtime_minutes,
            "pages": self.pages,
            "started_at": self.started_at,
            "deadline": self.deadline,
            "seconds_left": self.seconds_left,
            "stopped_reason": self.stopped_reason,
            "stopped_at": self.stopped_at,
        }
        if self.state == "running" and frontier_idle:
            out["state"] = "exhausted"
            out["stopped_reason"] = "url_exhaustion"
        return out


def validate(max_pages: int | None, runtime_minutes: int | None) -> None:
    if max_pages is not None and not (
        isinstance(max_pages, int)
        and not isinstance(max_pages, bool)
        and 1 <= max_pages <= MAX_PAGES_LIMIT
    ):
        raise ValueError(f"max_pages must be a whole number from 1 to {MAX_PAGES_LIMIT}, or null")
    if runtime_minutes is not None and not (
        isinstance(runtime_minutes, int)
        and not isinstance(runtime_minutes, bool)
        and 1 <= runtime_minutes <= MAX_RUNTIME_MINUTES
    ):
        raise ValueError(
            f"runtime_minutes must be a whole number from 1 to {MAX_RUNTIME_MINUTES}, or null"
        )


class RunLimits:
    def __init__(self, client: redis.Redis, frontier: RedisFrontier, *, namespace: str) -> None:
        self._r = client
        self._f = frontier
        self._key = f"{namespace}:fr:run"

    # -- operator side -------------------------------------------------------

    def start(self, *, max_pages: int | None, runtime_minutes: int | None) -> RunStatus:
        validate(max_pages, runtime_minutes)
        try:
            now = self._now()
            self._r.delete(self._key)
            self._r.hset(
                self._key,
                mapping={
                    "state": "running",
                    "max_pages": "" if max_pages is None else str(max_pages),
                    "runtime_minutes": "" if runtime_minutes is None else str(runtime_minutes),
                    "deadline": ""
                    if runtime_minutes is None
                    else f"{now + runtime_minutes * 60:.3f}",
                    "started_at": f"{now:.3f}",
                    "pages": "0",
                },
            )
            self._clear_own_pause()
        except redis.RedisError as exc:
            raise FrontierUnavailableError(f"run start: {exc}") from exc
        return self.status()

    def clear(self) -> RunStatus:
        """Forget the run and its limits (the counter too). Lifts only a pause this module set."""
        try:
            self._r.delete(self._key)
            self._clear_own_pause()
        except redis.RedisError as exc:
            raise FrontierUnavailableError(f"run clear: {exc}") from exc
        return self.status()

    def status(self) -> RunStatus:
        try:
            now = self._now()
            h = cast(dict[str, str], self._r.hgetall(self._key))
        except redis.RedisError as exc:
            raise FrontierUnavailableError(f"run status: {exc}") from exc
        if not h:
            return RunStatus("none", None, None, 0, None, None, None, None, None)
        deadline = float(h["deadline"]) if h.get("deadline") else None
        state = h.get("state", "running")
        return RunStatus(
            state=state,
            max_pages=int(h["max_pages"]) if h.get("max_pages") else None,
            runtime_minutes=int(h["runtime_minutes"]) if h.get("runtime_minutes") else None,
            pages=int(h.get("pages", 0)),
            started_at=float(h["started_at"]) if h.get("started_at") else None,
            deadline=deadline,
            stopped_reason=h.get("stopped_reason") or None,
            stopped_at=float(h["stopped_at"]) if h.get("stopped_at") else None,
            seconds_left=(max(0.0, deadline - now) if deadline and state == "running" else None),
        )

    # -- worker side ----------------------------------------------------------

    def active(self) -> bool:
        """True while a run is ``running`` (the only state in which pages are counted)."""
        try:
            return self._r.hget(self._key, "state") == "running"
        except redis.RedisError as exc:
            raise FrontierUnavailableError(f"run active: {exc}") from exc

    def count(self, pages: int = 1) -> None:
        try:
            self._r.hincrby(self._key, "pages", pages)
        except redis.RedisError as exc:
            raise FrontierUnavailableError(f"run count: {exc}") from exc

    def check(self) -> str | None:
        """Stop the run if a limit is hit; return the reason (``max_pages`` / ``time_limit``) or ``None``."""
        st = self.status()
        if st.state != "running":
            return None
        reason = None
        if st.max_pages is not None and st.pages >= st.max_pages:
            reason = "max_pages"
        elif st.deadline is not None and st.seconds_left == 0.0:
            reason = "time_limit"
        if reason is None:
            return None
        try:
            now = self._now()
            # first writer wins: a second worker hitting the same limit must not rewrite the reason
            if self._r.hget(self._key, "state") == "running":
                self._r.hset(
                    self._key,
                    mapping={
                        "state": "stopped",
                        "stopped_reason": reason,
                        "stopped_at": f"{now:.3f}",
                    },
                )
            self._f.pause(None, reason=PAUSE_PREFIX + reason)
        except redis.RedisError as exc:
            raise FrontierUnavailableError(f"run stop: {exc}") from exc
        return reason

    # -- internals -------------------------------------------------------------

    def _now(self) -> float:
        sec, usec = self._r.time()
        return sec + usec / 1e6

    def _clear_own_pause(self) -> None:
        if str(self._f.paused().get("*", "")).startswith(PAUSE_PREFIX):
            self._f.resume(None)
