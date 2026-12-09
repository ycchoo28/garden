"""The pre-launch check: nothing in a trial's folders can hand the agent extra guidance.

Native model calls do not pass through the trial, so their first prompt cannot be inspected.
"""

from __future__ import annotations

from pathlib import Path

from tests.shared.transcript import StepFailed

_FILES = (
    "AGENTS.md",
    "AGENTS.override.md",
    "CLAUDE.md",
    "CLAUDE.local.md",
    "GEMINI.md",
    ".mcp.json",
    "opencode.json",
    "opencode.jsonc",
)
_FOLDERS = (".agents", ".claude", ".codex", ".gemini", ".opencode")


def check_no_guidance(
    workspace: Path,
    home: Path,
    *,
    up_to: Path | None = None,
    generated: set[Path] | None = None,
) -> None:
    """Refuse a trial where an instruction or skill file is discoverable.

    A harness looks in its workspace, in every folder above it (up to `up_to`, where a sandbox
    hides the rest) and in its home. `generated` names the config files the adapter wrote.
    """
    found: list[Path] = []
    for folder in (workspace, home):
        found.extend(
            path
            for path in folder.rglob("*")
            if path.name in _FILES or (path.name == "skills" and path.is_dir())
        )
    for folder in (workspace, *workspace.parents):
        found.extend(folder / name for name in (*_FILES, *_FOLDERS) if (folder / name).exists())
        if folder == up_to:
            break
    found = [path for path in found if path not in (generated or set())]
    if found:
        listed = ", ".join(str(path) for path in dict.fromkeys(found))
        raise StepFailed(f"An instruction or skill file is discoverable by the trial: {listed}")


def check_home(home: Path, expected: set[str]) -> None:
    """A generated harness home holds only the files the adapter wrote."""
    extra = sorted(
        relative
        for path in home.rglob("*")
        if not path.is_dir() and (relative := path.relative_to(home).as_posix()) not in expected
    )
    if extra:
        raise StepFailed(f"The trial home holds unexpected files: {', '.join(extra)}")
