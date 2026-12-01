"""Migrator bootstrap must not need keyspace-creation rights when the keyspace already exists."""

from __future__ import annotations

from typing import Any

import pytest
from cassandra import InvalidRequest

from crawler2.core.configuration import ScyllaSettings
from crawler2.storage.scylla.migrations import Migrator, added_columns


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


# --- re-run tolerance of ALTER ... ADD (V012) ----------------------------------------------------

_CONFLICT = InvalidRequest("Invalid column name x because it conflicts with an existing column")


class _AlterSession:
    keyspace = "ks_under_test"

    def __init__(self, existing: dict[str, str], error: Exception | None = _CONFLICT) -> None:
        self._existing = existing
        self._error = error
        self.ran: list[str] = []

    def bind(self, cql: str, consistency: Any, values: Any) -> tuple[str, Any]:
        return (cql, values)

    def execute(self, statement: tuple[str, Any]) -> list[Any]:
        return [
            type("Row", (), {"column_name": name, "type": kind})()
            for name, kind in self._existing.items()
        ]

    def execute_raw(self, cql: str) -> list[Any]:
        self.ran.append(cql)
        if self._error is not None:
            raise self._error
        return []


def _migrator(session: _AlterSession) -> Migrator:
    return Migrator(session, ScyllaSettings(), applied_by="t", migrations=())  # type: ignore[arg-type]


ALTER = "ALTER TABLE ks_under_test.fetch_attempts ADD (correlation_id uuid, attempt_number int)"


def test_added_columns_parses_single_multi_and_nested_types() -> None:
    assert added_columns(ALTER) == (
        "fetch_attempts",
        {"correlation_id": "uuid", "attempt_number": "int"},
    )
    assert added_columns("ALTER TABLE t ADD c uuid") == ("t", {"c": "uuid"})
    assert added_columns("ALTER TABLE ks.t ADD (m frozen<map<text, int>>, n int)") == (
        "t",
        {"m": "frozen<map<text,int>>", "n": "int"},
    )
    assert added_columns("CREATE TABLE t (a int PRIMARY KEY)") is None
    assert added_columns("ALTER TABLE t ADD novalue") is None


def test_a_repeated_alter_with_identical_columns_is_tolerated() -> None:
    session = _AlterSession({"correlation_id": "uuid", "attempt_number": "int", "doc": "text"})
    _migrator(session)._execute_statement(ALTER)  # no exception
    assert session.ran == [ALTER]


def test_a_conflict_with_a_different_type_still_fails() -> None:
    session = _AlterSession({"correlation_id": "text", "attempt_number": "int"})
    with pytest.raises(InvalidRequest):
        _migrator(session)._execute_statement(ALTER)


def test_a_conflict_with_only_some_columns_present_still_fails() -> None:
    session = _AlterSession({"correlation_id": "uuid"})  # attempt_number is missing
    with pytest.raises(InvalidRequest):
        _migrator(session)._execute_statement(ALTER)


def test_other_errors_and_non_alter_statements_are_never_swallowed() -> None:
    other = InvalidRequest("unconfigured table fetch_attempts")
    with pytest.raises(InvalidRequest):
        _migrator(_AlterSession({"a": "int"}, other))._execute_statement(ALTER)
    with pytest.raises(InvalidRequest):
        _migrator(_AlterSession({"a": "int"}))._execute_statement(
            "CREATE TABLE t (a int PRIMARY KEY)"
        )


def test_a_clean_alter_just_runs() -> None:
    session = _AlterSession({}, error=None)
    _migrator(session)._execute_statement(ALTER)
    assert session.ran == [ALTER]
