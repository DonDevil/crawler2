"""Migrator bootstrap must not need keyspace-creation rights when the keyspace already exists."""

from __future__ import annotations

from typing import Any

import pytest

from crawler2.core.configuration import ScyllaSettings
from crawler2.storage.scylla.migrations import Migrator


class _Session:
    keyspace = "ks_under_test"

    def __init__(self, *, keyspace_exists: bool) -> None:
        self._exists = keyspace_exists
        self.raw: list[str] = []

    def bind(self, cql: str, consistency: Any, values: Any) -> tuple[str, Any]:
        return (cql, values)

    def execute(self, statement: tuple[str, Any]) -> list[Any]:
        return [object()] if self._exists else []

    def execute_raw(self, cql: str) -> list[Any]:
        self.raw.append(cql)
        return []


def _bootstrap(session: _Session) -> list[str]:
    Migrator(session, ScyllaSettings(), applied_by="t", migrations=())._bootstrap()  # type: ignore[arg-type]
    return session.raw


def test_existing_keyspace_is_not_recreated() -> None:
    raw = _bootstrap(_Session(keyspace_exists=True))
    assert not any("CREATE KEYSPACE" in cql for cql in raw)
    assert any("schema_migrations" in cql for cql in raw)
    assert any("schema_lock" in cql for cql in raw)


def test_missing_keyspace_is_created_first() -> None:
    raw = _bootstrap(_Session(keyspace_exists=False))
    assert "CREATE KEYSPACE IF NOT EXISTS ks_under_test" in raw[0]
    assert "tablets = {'enabled': false}" in raw[0]


@pytest.mark.parametrize("exists", [True, False])
def test_history_tables_are_always_ensured(exists: bool) -> None:
    raw = _bootstrap(_Session(keyspace_exists=exists))
    assert sum("CREATE TABLE IF NOT EXISTS" in cql for cql in raw) == 2
