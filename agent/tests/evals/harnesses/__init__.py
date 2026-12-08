"""The adapter registry: the only place that knows which harness names exist (ADR 0034).

Not to be confused with `tests/evals/harness.py`, which drives the scripted reference trials.
"""

from __future__ import annotations

from collections.abc import Callable

from tests.evals.harnesses.base import Harness
from tests.evals.harnesses.dsh import DshHarness

DEFAULT_HARNESS = DshHarness.name

# Each entry builds an adapter from the environment of the eval run.
HARNESSES: dict[str, Callable[[dict[str, str]], Harness]] = {
    DshHarness.name: DshHarness.from_environment,
}


def create_harness(name: str, environ: dict[str, str]) -> Harness:
    return HARNESSES[name](environ)
