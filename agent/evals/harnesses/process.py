"""Run one prepared harness process and enforce one trial's live budgets."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import threading
import time
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from evals.harnesses.base import (
    Cost,
    FinalAnswer,
    HarnessError,
    HarnessEvent,
    Launch,
    McpServers,
    TokenUsage,
    ToolCall,
)

# Provider keys of the eval gateway. No harness process ever receives them.
_NEVER_PASSED = frozenset({"GARDEN_EVAL_UPSTREAM_KEY", "GARDEN_AGENT_MODEL_API_KEY"})


@dataclass(frozen=True)
class HarnessRun:
    final_answer: str
    exit_code: int
    tool_calls: int
    # None when the harness reported no usage at all: unknown, not zero.
    tokens: int | None
    duration_seconds: float
    findings: list[dict[str, object]]
    budget_exceeded: str | None
    failure_reason: str | None
    stderr: str
    mcp_servers: tuple[str, ...] | None
    errors: tuple[HarnessError, ...]
    # False when the stream held no final answer, so nothing says how the turn ended.
    answered: bool
    stream: str
    cost_usd: float | None = None
    # True when the harness listed its MCP servers and they were exactly the allowed ones.
    mcp_verified: bool = False
    token_usage: TokenUsage | None = None


def _is_garden_tool(name: str) -> bool:
    lowered = name.lower()
    return lowered.startswith(
        (
            "garden_",
            "garden__",
            "garden.",
            "garden:",
            "garden/",
            "mcp_garden_",
            "mcp__garden__",
        )
    )


class _Collector:
    def __init__(
        self, budget_tool_calls: int, budget_tokens: int, allowed_mcp: frozenset[str] | None
    ) -> None:
        self.budget_tool_calls = budget_tool_calls
        self.budget_tokens = budget_tokens
        self.tool_calls = 0
        self.token_usage: TokenUsage | None = None
        self.final_answer = ""
        self.answered = False
        self.findings: list[dict[str, object]] = []
        self.budget_exceeded: str | None = None
        self.allowed_mcp = allowed_mcp
        self.mcp_servers: tuple[str, ...] | None = None
        self.mcp_verified = False
        # Set when the trial must end for a reason that is not a budget.
        self.contaminated = False
        self.cost_usd: float | None = None
        self.errors: list[HarnessError] = []
        self._counts: Counter[tuple[str, str]] = Counter()
        self._loop_findings: dict[tuple[str, str], dict[str, object]] = {}
        self.lock = threading.Lock()

    def add(self, event: HarnessEvent) -> None:
        with self.lock:
            match event:
                case ToolCall():
                    self._add_tool_call(event)
                case TokenUsage():
                    self.token_usage = (
                        event if self.token_usage is None else self.token_usage + event
                    )
                    if self.token_usage.budgeted >= self.budget_tokens:
                        self.budget_exceeded = "tokens"
                case Cost():
                    self.cost_usd = (self.cost_usd or 0) + event.usd
                case FinalAnswer():
                    self.final_answer = event.text
                    self.answered = True
                case McpServers():
                    self._add_servers(event.names)
                case HarnessError():
                    self.errors.append(event)

    def _add_servers(self, names: tuple[str, ...]) -> None:
        self.mcp_servers = names
        if self.allowed_mcp is None:
            return
        self.mcp_verified = frozenset(names) == self.allowed_mcp
        if not self.mcp_verified:
            self.contaminated = True
            loaded = ", ".join(sorted(names)) or "none"
            allowed = ", ".join(sorted(self.allowed_mcp)) or "none"
            self.errors.append(
                HarnessError(
                    f"unexpected MCP servers: loaded {loaded}, expected {allowed}",
                    infrastructure=True,
                )
            )

    def _add_tool_call(self, call: ToolCall) -> None:
        canonical_input = json.dumps(
            call.arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        key = (call.name, canonical_input)
        self._counts[key] += 1
        self.tool_calls += 1
        count = self._counts[key]
        if count == 5:
            finding: dict[str, object] = {
                "type": "loop",
                "tool": call.name,
                "count": count,
                "input_sha256": hashlib.sha256(canonical_input.encode()).hexdigest(),
            }
            self.findings.append(finding)
            self._loop_findings[key] = finding
        elif count > 5 and key in self._loop_findings:
            self._loop_findings[key]["count"] = count
        if not _is_garden_tool(call.name):
            self.findings.append({"type": "non_garden_tool", "tool": call.name})
        if self.tool_calls >= self.budget_tool_calls:
            self.budget_exceeded = "tool_calls"


# Shapes of credentials the run does not know the value of.
_CREDENTIAL_SHAPES = re.compile(
    r"(?<=Bearer )[A-Za-z0-9._~+/=-]{8,}"
    r"|\bsk-[A-Za-z0-9_-]{8,}"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+"
)


def redact(value: object, secrets: tuple[str, ...]) -> object:
    """Remove every credential from a string, or from every string inside a JSON value."""
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[REDACTED]")
                value = value.replace(json.dumps(secret)[1:-1], "[REDACTED]")
        return _CREDENTIAL_SHAPES.sub("[REDACTED]", value)
    if isinstance(value, list):
        return [redact(item, secrets) for item in cast(list[object], value)]
    if isinstance(value, dict):
        return {
            str(redact(key, secrets)): redact(item, secrets)
            for key, item in cast(dict[object, object], value).items()
        }
    return value


def _stop_process_group(process: subprocess.Popen[str]) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


def run_harness(
    launch: Launch,
    *,
    cwd: Path,
    budget_tool_calls: int,
    budget_seconds: float,
    budget_tokens: int,
) -> HarnessRun:
    """Run the harness in its own process group and stop it on the first live budget event."""
    started = time.monotonic()
    collector = _Collector(budget_tool_calls, budget_tokens, launch.mcp_servers)
    process = subprocess.Popen(
        launch.command,
        cwd=cwd,
        env={name: value for name, value in launch.env.items() if name not in _NEVER_PASSED},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        bufsize=1,
        start_new_session=True,
    )
    assert process.stdout is not None and process.stderr is not None
    stdout = process.stdout
    stderr_stream = process.stderr
    stderr_lines: list[str] = []
    stdout_lines: list[str] = []

    def read_events() -> None:
        for line in stdout:
            stdout_lines.append(line)
            for event in launch.parse(line):
                collector.add(event)

    def read_stderr() -> None:
        stderr_lines.extend(stderr_stream)

    readers = [
        threading.Thread(target=read_events, daemon=True),
        threading.Thread(target=read_stderr, daemon=True),
    ]
    try:
        for reader in readers:
            reader.start()

        deadline = started + budget_seconds
        while process.poll() is None:
            with collector.lock:
                budget_exceeded = collector.budget_exceeded
            if budget_exceeded is None and time.monotonic() >= deadline:
                budget_exceeded = "time"
            if budget_exceeded is not None:
                collector.budget_exceeded = budget_exceeded
                _stop_process_group(process)
                break
            if collector.contaminated:
                _stop_process_group(process)
                break
            time.sleep(0.02)

        process.wait()
        for reader in readers:
            reader.join(timeout=3)
    finally:
        if process.poll() is None:
            _stop_process_group(process)

    return HarnessRun(
        final_answer=str(redact(collector.final_answer, launch.secrets)),
        exit_code=int(process.returncode),
        tool_calls=collector.tool_calls,
        tokens=None if collector.token_usage is None else collector.token_usage.total,
        duration_seconds=round(time.monotonic() - started, 3),
        findings=cast(list[dict[str, object]], redact(collector.findings, launch.secrets)),
        budget_exceeded=collector.budget_exceeded,
        failure_reason=(
            f"budget_exceeded:{collector.budget_exceeded}"
            if collector.budget_exceeded is not None
            else None
        ),
        stderr=str(redact("".join(stderr_lines), launch.secrets)),
        mcp_servers=collector.mcp_servers,
        errors=tuple(
            replace(error, message=str(redact(error.message, launch.secrets)))
            for error in collector.errors
        ),
        answered=collector.answered,
        stream=str(redact("".join(stdout_lines), launch.secrets)),
        cost_usd=collector.cost_usd,
        mcp_verified=collector.mcp_verified,
        token_usage=collector.token_usage,
    )
