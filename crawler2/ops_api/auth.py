# ruff: noqa: E501  (long prose lines in module docstrings and comments)
"""Bearer-token authentication with scopes. Only SHA-256 hashes of tokens are stored."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

SCOPES = frozenset({"ops:read", "ops:control", "ops:admin"})
"""``ops:read`` all GETs; ``ops:control`` reversible state changes (review status, pause/resume);
``ops:admin`` the guarded sandbox reset only. Scopes do not imply each other."""


@dataclass(frozen=True, slots=True)
class Consumer:
    name: str
    scopes: frozenset[str]


class TokenStore:
    def __init__(self, consumers: dict[str, tuple[str, frozenset[str]]]) -> None:
        self._by_hash = {h: (n, s) for n, (h, s) in consumers.items()}

    @classmethod
    def load(cls, path: Path) -> TokenStore:
        if path.stat().st_mode & 0o077:
            raise PermissionError(f"{path} must not be accessible by group or others (chmod 600)")
        raw = json.loads(path.read_text())
        out: dict[str, tuple[str, frozenset[str]]] = {}
        for name, entry in raw.get("consumers", {}).items():
            scopes = frozenset(entry["scopes"])
            if not scopes <= SCOPES:
                raise ValueError(f"consumer {name!r} has unknown scopes {sorted(scopes - SCOPES)}")
            out[name] = (entry["sha256"], scopes)
        return cls(out)

    def authenticate(self, presented: str | None) -> Consumer | None:
        """Constant-time lookup by hash; ``None`` for a missing or unknown token."""
        if not presented:
            return None
        digest = hashlib.sha256(presented.encode()).hexdigest()
        found: Consumer | None = None
        for known, (name, scopes) in self._by_hash.items():
            if hmac.compare_digest(known, digest):
                found = Consumer(name, scopes)
        return found


def issue_token(path: Path, name: str, scopes: set[str]) -> str:
    """Create or replace consumer ``name`` in the token file and return the new token (shown once)."""
    if not scopes <= SCOPES or not scopes:
        raise ValueError(f"scopes must be a non-empty subset of {sorted(SCOPES)}")
    token = secrets.token_urlsafe(32)
    data = json.loads(path.read_text()) if path.exists() else {"consumers": {}}
    data["consumers"][name] = {
        "sha256": hashlib.sha256(token.encode()).hexdigest(),
        "scopes": sorted(scopes),
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
    os.chmod(path, 0o600)
    return token
