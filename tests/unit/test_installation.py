"""Installation-level check: every command in ``pyproject.toml`` exists in the installed env.

A stale environment (installed before a script was added) silently lacks the command; this found
``crawler2-ops`` missing on 2026-12-04. The remedy is ``make install``.
"""

from __future__ import annotations

import shutil
import sys
import tomllib
from importlib import metadata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DECLARED: dict[str, str] = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
    "scripts"
]


def test_the_operations_command_is_declared() -> None:
    assert DECLARED["crawler2-ops"] == "crawler2.ops_api.cli:main"


def test_installed_entry_points_match_pyproject() -> None:
    installed = {
        ep.name: ep.value
        for ep in metadata.distribution("crawler2").entry_points
        if ep.group == "console_scripts"
    }
    assert installed == DECLARED, "stale environment: run `make install`"


@pytest.mark.parametrize("name", sorted(DECLARED))
def test_every_command_resolves_to_a_callable(name: str) -> None:
    (ep,) = (
        e
        for e in metadata.distribution("crawler2").entry_points
        if e.group == "console_scripts" and e.name == name
    )
    assert callable(ep.load())


def test_the_executable_is_on_the_environment_path() -> None:
    found = shutil.which("crawler2-ops", path=str(Path(sys.executable).parent))
    assert found is not None, (
        "crawler2-ops is not installed next to this interpreter: run `make install`"
    )
