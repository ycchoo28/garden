"""The one interface every eval harness implements, and the events its stream is read into.

An adapter says what a harness needs, prepares one trial and reads the harness's own event stream.
The process, the budgets, the loop findings and the output capture are shared, in `process.py`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from evals.task_types import EvalTask

# What a provider says when an account has nothing left, as opposed to a passing rate limit.
QUOTA_REASON = re.compile(
    r"insufficient[ _-]+(quota|balance|credit|funds)|exceeded your current quota"
    r"|(quota|usage limit|credit balance)[ \w]{0,20}(exceeded|exhausted|reached|too low)"
    r"|(hit|reached) your [ \w]{0,20}limit",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: object


@dataclass(frozen=True)
class TokenUsage:
    """Tokens one model step used, split into input, cached, output and reasoning."""

    input: int = 0
    cached: int = 0
    output: int = 0
    reasoning: int = 0

    @property
    def budgeted(self) -> int:
        """Non-cached tokens counted against the trial's token budget."""
        return self.input + self.output + self.reasoning

    @property
    def total(self) -> int:
        """All tokens used, including cached input."""
        return self.input + self.cached + self.output + self.reasoning

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input=self.input + other.input,
            cached=self.cached + other.cached,
            output=self.output + other.output,
            reasoning=self.reasoning + other.reasoning,
        )

    def __sub__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input=self.input - other.input,
            cached=self.cached - other.cached,
            output=self.output - other.output,
            reasoning=self.reasoning - other.reasoning,
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "input": self.input,
            "cached": self.cached,
            "output": self.output,
            "reasoning": self.reasoning,
        }


@dataclass(frozen=True)
class Cost:
    """What the harness says the turn cost, in US dollars."""

    usd: float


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


HarnessEvent = ToolCall | TokenUsage | Cost | FinalAnswer | McpServers | HarnessError


@dataclass(frozen=True)
class Launch:
    """Everything the shared runner needs to run one prepared trial."""

    command: list[str]
    env: dict[str, str]
    # Reads one line of the harness's standard output. A parser may keep state between lines.
    parse: Callable[[str], list[HarnessEvent]]
    # Values removed from everything captured from the process.
    secrets: tuple[str, ...] = ()
    # The only MCP servers the harness may load. None where the harness is not checked.
    mcp_servers: frozenset[str] | None = None
    # Called once the trial is over, before its folder is removed.
    close: Callable[[], None] = lambda: None


@dataclass(frozen=True)
class TrialSetup:
    """What the eval runner gives an adapter to prepare one trial."""

    task: EvalTask
    model: str
    # Where the agent's MCP server reaches Garden: the trial's eval proxy.
    portal_url: str
    # Where a harness that uses Garden's model gateway sends its model requests: the trial API.
    gateway_url: str
    acting_token: str
    home: Path
    workspace: Path
    environ: dict[str, str]
    traceparent: str | None = None
    run_id: str | None = None
    trial_id: str | None = None


class Harness(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def secrets(self) -> tuple[str, ...]:
        """Credentials this harness holds, removed from every record and log of the run."""
        ...

    @property
    def effort(self) -> str | None:
        """The reasoning effort asked of the model, where the harness takes one."""
        ...

    @property
    def default_jobs(self) -> int: ...

    @property
    def max_jobs(self) -> int | None: ...

    @property
    def trial_parent(self) -> Path | None:
        """Where trial folders are made, if not the system temp folder."""
        ...

    def models(self, selected: list[str] | None) -> list[str]:
        """The models this run uses, or StepFailed saying what is wrong with the choice."""
        ...

    def prerequisites_missing(self, environ: dict[str, str]) -> list[str]:
        """What has to be installed or set up before the first trial."""
        ...

    def check(self, models: list[str]) -> None:
        """StepFailed, before the first trial, if the login or a model does not work."""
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
