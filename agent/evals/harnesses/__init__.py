"""The adapter registry: the only place that knows which harness names exist (ADR 0034).

Not to be confused with `evals/running/harness.py`, which drives the scripted reference trials.
"""

from __future__ import annotations

from collections.abc import Callable

from evals.harnesses.agy import AgyHarness
from evals.harnesses.base import Harness
from evals.harnesses.claude import ClaudeHarness
from evals.harnesses.codex import CodexHarness
from evals.harnesses.dsh import DshHarness
from evals.harnesses.native import NativeHarness
from evals.harnesses.opencode import OpenCodeHarness

DEFAULT_HARNESS = DshHarness.name

# The harnesses with a login of their own, which `just agent-eval-login` creates.
LOGIN_HARNESSES: dict[str, type[NativeHarness]] = {
    ClaudeHarness.name: ClaudeHarness,
    CodexHarness.name: CodexHarness,
    AgyHarness.name: AgyHarness,
    OpenCodeHarness.name: OpenCodeHarness,
}


def _native(adapter: type[NativeHarness]) -> Callable[[dict[str, str], str | None], Harness]:
    return lambda environ, effort: adapter(environ=environ, effort=effort)


# Each entry builds an adapter from the environment of the eval run and the asked effort.
HARNESSES: dict[str, Callable[[dict[str, str], str | None], Harness]] = {
    DshHarness.name: DshHarness.from_environment,
    **{name: _native(adapter) for name, adapter in LOGIN_HARNESSES.items()},
}


def create_harness(name: str, environ: dict[str, str], effort: str | None = None) -> Harness:
    return HARNESSES[name](environ, effort)
