# ruff: noqa: E501  (long prose lines in docstrings, as in the other ops_api modules)
"""Dependency readiness for ``GET /v1/ready``.

``/v1/health`` answers "is this process alive"; readiness answers "can it do its work right now". Each dependency is
probed with the service's own authenticated connection settings (no separate, weaker path), under a bounded time, and
reported as a status plus a *reason code*. Exception text is never returned: it can carry hostnames or credentials.
A dependency outage makes the service ``not_ready``; it does not make the endpoint fail.
"""

from __future__ import annotations

import socket
import ssl
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

HEALTHY = "healthy"
UNAVAILABLE = "unavailable"

Check = Callable[[], Mapping[str, Any] | None]
"""Raises on failure. May return extra fields; a returned ``status`` overrides ``healthy`` (e.g. ``schema_outdated``)."""

CHECK_DEADLINE_S = 12.0
"""Upper bound per dependency, over and above each client's own timeout."""


class DependencyProblemError(Exception):
    """A deliberate, already-classified failure: ``code`` is the reason, ``status`` the dependency state."""

    def __init__(self, code: str, status: str = UNAVAILABLE) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    todo: list[BaseException] = [exc]
    while todo and len(seen) < 12:
        e = todo.pop()
        if e in seen:
            continue
        seen.append(e)
        for nxt in (e.__cause__, e.__context__):
            if nxt is not None:
                todo.append(nxt)
        errors = getattr(
            e, "errors", None
        )  # cassandra NoHostAvailable: {address: underlying error}
        if isinstance(errors, dict):
            todo.extend(v for v in errors.values() if isinstance(v, BaseException))
    return seen


def classify(exc: BaseException) -> str:
    """A stable reason code for a failure. Most specific cause wins; never the message."""
    names = {type(e).__name__ for e in _chain(exc)}
    kinds = _chain(exc)
    if any(isinstance(e, ssl.SSLError | ssl.CertificateError) for e in kinds):
        return "tls_failed"
    if names & {"AuthenticationFailed", "AuthenticationError"}:
        return "authentication_failed"
    if names & {"NoPermissionError", "AuthorizationException", "Unauthorized"}:
        return "access_denied"
    # redis-py defines its own TimeoutError/ConnectionError (not the builtins), hence the names.
    if any(isinstance(e, TimeoutError | socket.timeout) for e in kinds) or names & {
        "TimeoutError",
        "OperationTimedOut",
    }:
        return "timeout"
    if any(isinstance(e, OSError) for e in kinds) or names & {"ConnectionError", "NoHostAvailable"}:
        return "connection_failed"
    return "error"


def _run(check: Check) -> dict[str, Any]:
    try:
        extra = dict(check() or {})
    except DependencyProblemError as problem:
        return {"status": problem.status, "reason": problem.code}
    except Exception as exc:  # noqa: BLE001 -- any failure is a readiness verdict, not a crash
        return {"status": UNAVAILABLE, "reason": classify(exc)}
    extra.setdefault("status", HEALTHY)
    return extra


def evaluate(
    checks: Mapping[str, Check], *, deadline_s: float = CHECK_DEADLINE_S
) -> dict[str, Any]:
    """Run every check concurrently; one slow dependency cannot hold up the answer past ``deadline_s``."""
    if not checks:
        return {"status": "ready", "dependencies": {}}
    pool = ThreadPoolExecutor(max_workers=len(checks), thread_name_prefix="ready")
    futures = {name: pool.submit(_run, fn) for name, fn in checks.items()}
    results: dict[str, Any] = {}
    for name, fut in futures.items():
        try:
            results[name] = fut.result(timeout=deadline_s)
        except FutureTimeout:
            results[name] = {"status": UNAVAILABLE, "reason": "timeout"}
    pool.shutdown(wait=False, cancel_futures=True)
    ready = all(r["status"] == HEALTHY for r in results.values())
    return {"status": "ready" if ready else "not_ready", "dependencies": results}
