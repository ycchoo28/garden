"""The Claude Code adapter, driven through the model-run entry point on recorded streams (#55)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from evals.grading.judge import judge_from_environment
from evals.harnesses import create_harness
from evals.harnesses.native import TurnSpec
from evals.running.model_trials import run_model_trials
from evals.task_types import EvalTask
from evals.tasks import DRAFT_ONE_RECEIPT
from tests.evals.world.trial_world import ReplayClaude, fake_trial_world
from tests.shared.transcript import StepFailed

RECORDED = Path(__file__).with_name("streams") / "claude"


def _recorded(name: str) -> list[str]:
    return (RECORDED / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()


def _run(
    tmp_path: Path,
    streams: dict[int, Sequence[str]],
    *,
    task: EvalTask = DRAFT_ONE_RECEIPT,
    repeat: int = 1,
    hang: dict[int, float] | None = None,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    summary, _ = run_model_trials(
        [task],
        ["claude-haiku-5-5"],
        repeat=repeat,
        jobs=1,
        run_id="run-test",
        output=tmp_path / "output",
        logins={"acting": "acting-token", "grader": "grader-token"},
        harness=ReplayClaude(tmp_path / "logins", streams, hang=hang, effort="medium"),
    )
    return summary, cast(list[dict[str, object]], summary["trials"])


def _edited(lines: list[str], edit: str) -> list[str]:
    events = [cast(dict[str, object], json.loads(line)) for line in lines]
    for event in events:
        if edit == "no usage":
            event.pop("modelUsage", None)
            cast(dict[str, object], event.get("message", {})).pop("usage", None)
        elif event.get("subtype") == "init":
            servers = cast(list[object], event["mcp_servers"])
            servers.append({"name": "personal-notes", "status": "connected"})
    return [json.dumps(event) for event in events]


@pytest.mark.parametrize(("passes", "outcome"), [(True, "passed"), (False, "failed")])
def test_a_recorded_turn_is_graded_and_recorded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, passes: bool, outcome: str
) -> None:
    fake_trial_world(monkeypatch, graders_pass=lambda _: passes)

    _, trials = _run(tmp_path, {1: _recorded("tool_call_and_answer")})

    trial = trials[0]
    assert trial["outcome"] == outcome
    assert (trial["harness"], trial["harness_version"]) == ("claude", "1.2.3")
    assert (trial["model"], trial["effort"]) == ("claude-haiku-5-5", "medium")
    assert (trial["tool_calls"], trial["tokens"], trial["mcp_verified"]) == (1, 270, True)
    assert trial["token_usage"] == {"input": 220, "cached": 10, "output": 40, "reasoning": 0}
    assert cast(float, trial["cost_usd"]) > 0
    assert trial["findings"] == []


def test_usage_that_is_not_reported_stays_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_trial_world(monkeypatch)

    _, trials = _run(tmp_path, {1: _edited(_recorded("tool_call_and_answer"), "no usage")})

    assert trials[0]["outcome"] == "passed"
    assert trials[0]["tokens"] is None
    assert trials[0]["token_usage"] is None
    assert trials[0]["cost_usd"] is None


def test_an_unexpected_mcp_server_ends_the_trial_as_contaminated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_trial_world(monkeypatch)
    lines = _edited(_recorded("tool_call_and_answer"), "extra server")

    _, trials = _run(tmp_path, {1: lines}, hang={1: 30})

    assert trials[0]["outcome"] == "infrastructure_error"
    assert "personal-notes" in cast(str, trials[0]["failure_reason"])
    assert trials[0]["mcp_verified"] is False
    assert cast(float, trials[0]["duration_seconds"]) < 20


@pytest.mark.parametrize(
    ("recording", "reason", "stops"),
    [
        ("login_refused", "just agent-eval-login claude", True),
        ("credit_exhausted", "quota exhausted", True),
        ("rate_limited", "HTTP 429", False),
    ],
)
def test_recorded_provider_refusals_are_infrastructure_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, recording: str, reason: str, stops: bool
) -> None:
    fake_trial_world(monkeypatch)
    # A plain question loads no MCP server; a trial must have Garden's.
    lines = [_recorded("tool_call_and_answer")[0], *_recorded(recording)[1:]]

    summary, trials = _run(tmp_path, {1: lines, 2: lines}, repeat=2)

    assert trials[0]["outcome"] == "infrastructure_error"
    assert reason in cast(str, trials[0]["failure_reason"])
    assert bool(summary["stopped"]) is stops
    assert trials[1]["aborted"] is stops


def test_a_malformed_stream_is_an_infrastructure_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_trial_world(monkeypatch)

    _, trials = _run(tmp_path, {1: ["Segmentation fault", '{"type":', "[]"]})

    assert trials[0]["outcome"] == "infrastructure_error"
    assert trials[0]["tokens"] is None
    assert trials[0]["token_usage"] is None


@pytest.mark.parametrize(
    ("budget", "hang"),
    [("budget_tool_calls", 30.0), ("budget_tokens", 30.0), ("budget_seconds", 30.0)],
)
def test_each_budget_stops_a_claude_trial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, budget: str, hang: float
) -> None:
    fake_trial_world(monkeypatch)
    # The recorded turn up to its first tool call, which then never finishes.
    lines = _recorded("tool_call_and_answer")
    cut = next(index for index, line in enumerate(lines) if '"tool_use"' in line)
    task = cast(EvalTask, replace(DRAFT_ONE_RECEIPT, **{budget: 1}))  # type: ignore[arg-type]

    _, trials = _run(tmp_path, {1: [*lines[: cut + 1], lines[cut]]}, task=task, hang={1: hang})

    assert trials[0]["outcome"] == "budget_exceeded"
    assert cast(float, trials[0]["duration_seconds"]) < 20


@pytest.mark.parametrize("model", ["haiku", "claude-sonnet", "claude-3-5-sonnet-latest", "gpt-5"])
def test_only_a_full_model_id_is_accepted(tmp_path: Path, model: str) -> None:
    harness = ReplayClaude(tmp_path, {})

    with pytest.raises(StepFailed, match="not a full Claude model id"):
        harness.models([model])
    with pytest.raises(StepFailed, match="needs --model"):
        harness.models(None)
    assert harness.models(["claude-haiku-5-5", "claude-sonnet-5-5"]) == [
        "claude-haiku-5-5",
        "claude-sonnet-5-5",
    ]
    assert harness.default_jobs == 1


def test_dsh_takes_no_effort_and_claude_only_known_ones() -> None:
    with pytest.raises(StepFailed, match="no --effort"):
        create_harness("dsh", {"GARDEN_EVAL_MODELS": "a"}, "low")
    with pytest.raises(StepFailed, match="takes no effort"):
        create_harness("claude", {}, "tiny")


def test_the_claude_judge_defaults_to_sonnet_at_low_effort(tmp_path: Path) -> None:
    environ = {"GARDEN_EVAL_JUDGE": "claude", "GARDEN_EVAL_LOGIN_DIR": str(tmp_path)}

    judge = judge_from_environment(environ)

    assert judge.model == "claude-sonnet-5-5"
    assert judge.allow_same_family is False
    with pytest.raises(StepFailed, match="just agent-eval-login claude"):
        judge.check()


def test_a_plain_question_has_no_tools_and_a_trial_only_garden(tmp_path: Path) -> None:
    harness = ReplayClaude(tmp_path, {})
    spec = TurnSpec("claude-haiku-5-5", "low", "-p is a prompt", tmp_path, system_prompt="Judge.")

    turn = harness.turn(spec)

    assert turn.args[-2:] == ["--", "-p is a prompt"]
    assert {"--tools=", "--system-prompt=Judge.", "--strict-mcp-config"} <= set(turn.args)
    assert turn.files == {}
    assert "--bare" not in turn.args
    assert int(turn.env["MCP_TOOL_TIMEOUT"]) > 10 * 60 * 1000
