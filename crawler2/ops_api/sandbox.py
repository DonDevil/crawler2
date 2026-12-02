# ruff: noqa: E501  (long prose lines in module docstrings and comments)
"""The ONLY destructive operation of the operational API: reset of the demo sandbox.

Guarded on purpose. It can never touch the live keyspace, never runs FLUSHALL/FLUSHDB or deletes arbitrary Redis
keys, never drops an arbitrary keyspace: it drops and recreates exactly one configured sandbox keyspace and removes
the keys under exactly one configured sandbox Redis namespace (SCAN + UNLINK on ``<namespace>:*``). Disabled unless
configured; needs the ``ops:admin`` scope and an exact confirmation phrase.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import structlog

from crawler2.ops_api.server import OpsError

log = structlog.get_logger("crawler2.ops_api.sandbox")

SANDBOX_KEYSPACE = re.compile(r"^crawler2_demo[a-z0-9_]{0,24}$")
SANDBOX_NAMESPACE = re.compile(r"^[a-z0-9_-]*demo[a-z0-9_-]*$")
_UNLINK_BATCH = 500


@dataclass(frozen=True, slots=True)
class SandboxConfig:
    keyspace: str
    redis_namespace: str
    live_keyspace: str
    live_redis_namespace: str

    def validate(self) -> None:
        if not SANDBOX_KEYSPACE.match(self.keyspace):
            raise ValueError("sandbox keyspace must match crawler2_demo[a-z0-9_]{0,24}")
        if self.keyspace == self.live_keyspace:
            raise ValueError("sandbox keyspace equals the live keyspace")
        if not SANDBOX_NAMESPACE.match(self.redis_namespace):
            raise ValueError("sandbox Redis namespace must contain 'demo' and only [a-z0-9_-]")
        if self.redis_namespace == self.live_redis_namespace:
            raise ValueError("sandbox Redis namespace equals the live namespace")

    @property
    def confirmation(self) -> str:
        return f"reset {self.keyspace}"


class SandboxResetter:
    def __init__(
        self,
        config: SandboxConfig,
        *,
        recreate_keyspace: Callable[[str], None],
        delete_namespace: Callable[[str], int],
    ) -> None:
        config.validate()
        self._config = config
        self._recreate = recreate_keyspace
        self._delete_ns = delete_namespace

    def reset(self, confirm: str, actor: str) -> dict[str, Any]:
        if confirm != self._config.confirmation:
            raise OpsError(
                400,
                "confirmation_mismatch",
                f'confirm must be exactly "{self._config.confirmation}"',
            )
        log.warning(
            "ops.sandbox_reset.start",
            actor=actor,
            keyspace=self._config.keyspace,
            redis_namespace=self._config.redis_namespace,
        )
        self._recreate(self._config.keyspace)
        removed = self._delete_ns(self._config.redis_namespace)
        log.warning("ops.sandbox_reset.done", actor=actor, redis_keys_removed=removed)
        return {
            "keyspace": self._config.keyspace,
            "redis_namespace": self._config.redis_namespace,
            "redis_keys_removed": removed,
            "objects_removed": "not_handled",
        }


def delete_redis_namespace(client: Any, namespace: str) -> int:
    """SCAN + UNLINK only keys of ``<namespace>:*``; refuses an empty namespace. Never FLUSH*."""
    if not SANDBOX_NAMESPACE.match(namespace):
        raise ValueError("refusing a namespace that is not a sandbox namespace")
    removed, batch = 0, []
    for key in client.scan_iter(match=f"{namespace}:*", count=_UNLINK_BATCH):
        batch.append(key)
        if len(batch) >= _UNLINK_BATCH:
            removed += client.unlink(*batch)
            batch = []
    if batch:
        removed += client.unlink(*batch)
    return removed
