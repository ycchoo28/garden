"""Each native adapter's recorded streams, driven through the model-run entry point.

Claude Code has its own file; the others share the same list of cases.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

import pytest

from evals.running.model_trials import run_model_trials
from evals.task_types import EvalTask
from evals.tasks import DRAFT_ONE_RECEIPT
from tests.evals.world.trial_world import (
    ReplayAgy,
    ReplayCodex,
    ReplayNative,
    ReplayOpenCode,
    fake_trial_world,
)
from tests.shared.transcript import StepFailed

STREAMS = Path(__file__).with_name("streams")
Event = dict[str, object]


def _without_codex_usage(event: Event) -> None:
    event.pop("usage", None)


def _codex_foreign_call(event: Event) -> None:
    item = cast(Event, event.get("item", {}))
    if item.get("type") == "mcp_tool_call":
        item["server"] = "personal-notes"


def _without_agy_usage(event: Event) -> None:
    for part in ("step_update", "result"):
        cast(Event, event.get(part, {})).pop("usage", None)


def _agy_foreign_call(event: Event) -> None:
    info = cast(Event, cast(Event, event.get("step_update", {})).get("tool_info", {}))
    if info:
        cast(Event, info["parameters"])["ServerName"] = "personal-notes"


def _without_opencode_usage(event: Event) -> None:
    cast(Event, event.get("part", {})).pop("tokens", None)
    for session in cast(list[Event], event.get("sessions", [])):
        session.pop("tokens", None)


def _opencode_foreign_server(event: Event) -> None:
    if event.get("type") == "eval.mcp":
        cast(list[str], event["servers"]).append("personal-notes")


def _as_a_trial(event: Event) -> None:
    """A recording made from a question lists no MCP server; a trial lists Garden's."""
    if event.get("type") == "eval.mcp":
        event["servers"] = ["garden"]


@dataclass(frozen=True)
class Case:
    name: str
    adapter: type[ReplayNative]
    model: str
    # What the recorded turn reports.
    tokens: int
    # Whether the command line lists its MCP servers.
    lists_servers: bool
    remove_usage: Callable[[Event], None]
    add_foreign_server: Callable[[Event], None]
    # Marks the line that carries the first tool call, and how to make it a second call.
    tool_call: str
    again: tuple[str, str]
    refusals: tuple[tuple[str, str, bool], ...]
    aliases: tuple[str, ...]
    # Applied to a refusal recording before it is replayed.
    adapt_refusal: Callable[[Event], None] | None = None


CASES = [
    Case(
        name="codex",
        adapter=ReplayCodex,
        model="gpt-6-luna",
        tokens=240,
        lists_servers=False,
        remove_usage=_without_codex_usage,
        add_foreign_server=_codex_foreign_call,
        tool_call='"item.started"',
        again=('"id":"', '"id":"again-'),
        refusals=(
            ("login_refused", "just agent-eval-login codex", True),
            ("usage_limit", "quota exhausted", True),
            ("rate_limited", "HTTP 429", False),
            ("outage", "HTTP 503", False),
        ),
        aliases=("gpt", "o-latest", "gpt-5-latest", "claude-haiku-5-5"),
    ),
    Case(
        name="agy",
        adapter=ReplayAgy,
        model="gemini-3.8-flash",
        tokens=240,
        lists_servers=False,
        remove_usage=_without_agy_usage,
        add_foreign_server=_agy_foreign_call,
        tool_call='"step_type":"tool"',
        again=('"step_index":', '"step_index":9'),
        refusals=(
            ("login_refused", "just agent-eval-login agy", True),
            ("daily_quota", "quota exhausted", True),
            ("unknown_model", "model refused", True),
            ("rate_limited", "HTTP 429", False),
            ("outage", "HTTP 503", False),
        ),
        aliases=("gemini", "gemini-3.8-flash-high", "gemini-pro-latest", "pro"),
    ),
    Case(
        name="opencode",
        adapter=ReplayOpenCode,
        model="anthropic/claude-haiku-5-5",
        tokens=240,
        lists_servers=True,
        remove_usage=_without_opencode_usage,
        add_foreign_server=_opencode_foreign_server,
        tool_call='"type":"tool_use"',
        again=('"id":"', '"id":"again-'),
        refusals=(
            ("login_refused", "just agent-eval-login opencode", True),
            ("insufficient_quota", "quota exhausted", True),
            ("unknown_model", "model refused", True),
            ("unknown_variant", "model refused", True),
            ("rate_limited", "HTTP 429", False),
            ("long_wait", "HTTP 429", False),
            ("outage", "HTTP 503", False),
            ("tools_never_connected", "never connected", False),
        ),
        aliases=("claude-haiku-5-5", "anthropic/", "anthropic/claude-latest", "sonnet"),
        adapt_refusal=_as_a_trial,
    ),
]
each = pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])


def _recorded(case: Case, name: str) -> list[str]:
    return (STREAMS / case.name / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()


def _edited(lines: list[str], edit: Callable[[Event], None]) -> list[str]:
    events = [cast(Event, json.loads(line)) for line in lines]
    for event in events:
        edit(event)
    return [json.dumps(event, separators=(",", ":")) for event in events]


def _run(
    case: Case,
    tmp_path: Path,
    streams: dict[int, Sequence[str]],
    *,
    task: EvalTask = DRAFT_ONE_RECEIPT,
    repeat: int = 1,
    hang: float = 0,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    harness = case.adapter(tmp_path / "logins", streams, hang={n: hang for n in streams})
    summary, _ = run_model_trials(
        [task],
        [case.model],
        repeat=repeat,
        jobs=1,
        run_id="run-test",
        output=tmp_path / "output",
        logins={"acting": "acting-token", "grader": "grader-token"},
        harness=harness,
    )
    return summary, cast(list[dict[str, object]], summary["trials"])


@each
@pytest.mark.parametrize(("passes", "outcome"), [(True, "passed"), (False, "failed")])
def test_a_recorded_turn_is_graded_and_recorded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: Case, passes: bool, outcome: str
) -> None:
    fake_trial_world(monkeypatch, graders_pass=lambda _: passes)

    _, trials = _run(case, tmp_path, {1: _recorded(case, "tool_call_and_answer")})

    trial = trials[0]
    assert trial["outcome"] == outcome
    assert (trial["harness"], trial["model"]) == (case.name, case.model)
    assert (trial["tool_calls"], trial["tokens"]) == (1, case.tokens)
    assert trial["token_usage"] == {"input": 120, "cached": 80, "output": 30, "reasoning": 10}
    assert trial["mcp_verified"] is case.lists_servers
    assert trial["findings"] == []


@each
def test_usage_that_is_not_reported_stays_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: Case
) -> None:
    fake_trial_world(monkeypatch)
    lines = _edited(_recorded(case, "tool_call_and_answer"), case.remove_usage)

    _, trials = _run(case, tmp_path, {1: lines})

    assert (trials[0]["outcome"], trials[0]["tokens"], trials[0]["cost_usd"]) == (
        "passed",
        None,
        None,
    )


@each
def test_an_unexpected_mcp_server_ends_the_trial_as_contaminated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: Case
) -> None:
    fake_trial_world(monkeypatch)
    lines = _edited(_recorded(case, "tool_call_and_answer"), case.add_foreign_server)

    _, trials = _run(case, tmp_path, {1: lines}, hang=30)

    assert trials[0]["outcome"] == "infrastructure_error"
    assert "personal-notes" in cast(str, trials[0]["failure_reason"])
    assert trials[0]["mcp_verified"] is False
    assert cast(float, trials[0]["duration_seconds"]) < 20


@each
def test_recorded_provider_refusals_are_infrastructure_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: Case
) -> None:
    for recording, reason, stops in case.refusals:
        fake_trial_world(monkeypatch)
        lines = _recorded(case, recording)
        if case.adapt_refusal is not None:
            lines = _edited(lines, case.adapt_refusal)

        summary, trials = _run(case, tmp_path / recording, {1: lines, 2: lines}, repeat=2)

        assert trials[0]["outcome"] == "infrastructure_error", recording
        assert reason in cast(str, trials[0]["failure_reason"]), recording
        assert bool(summary["stopped"]) is stops, recording
        assert trials[1]["aborted"] is stops, recording


@each
def test_a_malformed_stream_is_an_infrastructure_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: Case
) -> None:
    fake_trial_world(monkeypatch)

    _, trials = _run(case, tmp_path, {1: ["Segmentation fault", '{"type":', "[]"]})

    assert trials[0]["outcome"] == "infrastructure_error"
    assert trials[0]["tokens"] is None
    assert trials[0]["token_usage"] is None


@each
@pytest.mark.parametrize("budget", ["budget_tool_calls", "budget_tokens", "budget_seconds"])
def test_each_budget_stops_a_trial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: Case, budget: str
) -> None:
    fake_trial_world(monkeypatch)
    lines = _recorded(case, "tool_call_and_answer")
    first = next(line for line in lines if case.tool_call in line)
    second = first.replace(*case.again)
    task = cast(EvalTask, replace(DRAFT_ONE_RECEIPT, **{budget: 1}))  # type: ignore[arg-type]

    _, trials = _run(case, tmp_path, {1: [*lines, second]}, task=task, hang=30)

    assert trials[0]["outcome"] == "budget_exceeded"
    assert cast(float, trials[0]["duration_seconds"]) < 20


@each
def test_only_a_full_model_id_is_accepted(tmp_path: Path, case: Case) -> None:
    harness = case.adapter(tmp_path, {})

    assert harness.models([case.model]) == [case.model]
    for alias in case.aliases:
        with pytest.raises(StepFailed):
            harness.models([alias])
    assert harness.default_jobs == 1


def test_agy_cannot_switch_web_search_off_and_so_refuses_such_a_task(tmp_path: Path) -> None:
    assert ReplayAgy(tmp_path, {}).disables_web_tools is False
    assert ReplayCodex(tmp_path, {}).disables_web_tools is True
