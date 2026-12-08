"""The one interface every eval harness implements, and the events its stream is read into.

An adapter says what a harness needs, prepares one trial and reads the harness's own event stream.
The process, the budgets, the loop findings and the output capture are shared, in `process.py`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from tests.evals.task_types import EvalTask


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: object


@dataclass(frozen=True)
class TokenUsage:
    """Tokens one model step used, to add to the trial's total."""

    tokens: int


@dataclass(frozen=True)
class FinalAnswer:
    text: str


@dataclass(frozen=True)
class McpServers:
    """The MCP servers the harness says it loaded."""

    names: tuple[str, ...]


@dataclass(frozen=True)
class HarnessError:
    """An error the harness reports. Infrastructure errors say nothing about the agent."""

    message: str
    infrastructure: bool
    # A login failure or an exhausted quota: no later trial can succeed either.
    stops_run: bool = False


HarnessEvent = ToolCall | TokenUsage | FinalAnswer | McpServers | HarnessError


@dataclass(frozen=True)
class Launch:
    """Everything the shared runner needs to run one prepared trial."""

    command: list[str]
    env: dict[str, str]
    # Reads one line of the harness's standard output. A parser may keep state between lines.
    parse: Callable[[str], list[HarnessEvent]]
    # Values removed from everything captured from the process.
    secrets: tuple[str, ...] = ()


@dataclass(frozen=True)
class TrialSetup:
    """What the eval runner gives an adapter to prepare one trial."""

    task: EvalTask
    model: str
    portal_url: str
    acting_token: str
    home: Path
    workspace: Path
    environ: dict[str, str]
    traceparent: str | None = None


class Harness(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def secrets(self) -> tuple[str, ...]:
        """Credentials this harness holds, removed from every record and log of the run."""
        ...

    def models(self, selected: str | None) -> list[str]:
        """The models this run uses, or StepFailed saying what is wrong with the choice."""
        ...

    def prerequisites_missing(self, environ: dict[str, str]) -> list[str]:
        """What has to be installed or set up before the first trial."""
        ...

    def version(self) -> str: ...

    @property
    def disables_web_tools(self) -> bool:
        """Whether `prepare` turns web tools off for a task that asks for that."""
        ...

    def trial_api_env(self, *, model: str, token_budget: int) -> dict[str, str]:
        """Settings the trial's own API needs for this harness."""
        ...

    def prepare(self, setup: TrialSetup) -> Launch:
        """Write the trial's configuration and return how to run it."""
        ...

    def explain(self, error: HarnessError, model: str) -> HarnessError:
        """A closer look at an error after the trial, where the stream alone cannot tell."""
        ...

    def gateway_tokens(self, api_url: str, acting_token: str) -> int | None:
        """The tokens Garden's model gateway counted, or None if the harness does not use it."""
        ...
