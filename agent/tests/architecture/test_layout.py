"""Eval and test code stays in folders: no loose modules at the top of `evals` or `tests`.

At the top of `evals` are only the entry point and the types that every group uses. Tasks go in
`evals/tasks/<area>/`, and tests in `tests/unit/<package>/` or `tests/evals/<group>/`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

AGENT_ROOT = Path(__file__).resolve().parents[2]
ALLOWED = {
    "evals": {"__init__.py", "run.py", "task_types.py"},
    "tests": {"__init__.py", "conftest.py"},
}


def loose_modules(agent: Path) -> list[str]:
    return sorted(
        f"{folder}/{path.name}"
        for folder, allowed in ALLOWED.items()
        for path in (agent / folder).glob("*.py")
        if path.name not in allowed
    )


def test_no_loose_modules_at_the_top_of_evals_or_tests() -> None:
    assert loose_modules(AGENT_ROOT) == [], "Move each module into the folder for what it does."


@pytest.mark.parametrize("relative", ["evals/grading.py", "evals/task_9.py", "tests/test_cli.py"])
def test_a_loose_module_fails(tmp_path: Path, relative: str) -> None:
    (tmp_path / relative).parent.mkdir(parents=True)
    (tmp_path / relative).touch()
    assert loose_modules(tmp_path) == [relative]
