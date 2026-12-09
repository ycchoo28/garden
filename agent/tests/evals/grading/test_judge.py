"""The independent judge and web_tools_off, driven through the model-run entry points (#54)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from evals.grading.judge import Judge, judge_from_environment, model_family
from evals.grading.knowledge_grading import ScriptedJudgeModel
from evals.harnesses.base import TrialSetup
from evals.harnesses.dsh import DshHarness
from evals.running import model_trials, runner
from evals.running.model_trials import run_model_trials, run_real_model_eval
from evals.tasks import DRAFT_ONE_RECEIPT
from evals.tasks.knowledge.knowledge_answers import HOTEL_LIMIT
from tests.evals.world.trial_world import ReplayDsh, fake_trial_world, refusing_upstream
from tests.shared.transcript import StepFailed

LOGINS = {"acting": "acting-token", "grader": "grader-token"}
ANSWER = [json.dumps({"type": "final", "text": "220 dollars"})]


@pytest.mark.parametrize(
    ("model", "family"),
    [
        ("claude-haiku-5-5", "claude"),
        ("anthropic/claude-sonnet-5-5", "claude"),
        ("us.anthropic.claude-opus-5-5-v1:0", "claude"),
        ("gpt-5.2-codex", "gpt"),
        ("openrouter/openai/o3-mini", "gpt"),
        ("google/gemini-3-pro", "gemini"),
        ("qwen2.5-72b", "qwen"),
        ("meta-llama/Meta-Llama-3.1-70B", "llama"),
        ("deepseek/deepseek-chat:free", "deepseek"),
        ("acme/house-model-2", "house"),
    ],
)
def test_model_family_is_read_from_plain_and_prefixed_ids(model: str, family: str) -> None:
    assert model_family(model) == family


def _scripted_judge(model: str, *, allow_same_family: bool = False) -> Judge:
    return Judge(
        model=model,
        client=ScriptedJudgeModel(lambda _: ("pass", "It matches.")),
        allow_same_family=allow_same_family,
    )


def _run(
    tmp_path: Path, harness: DshHarness, judge: Judge | None, *, repeat: int = 1
) -> list[dict[str, object]]:
    summary, _ = run_model_trials(
        [HOTEL_LIMIT],
        ["openai/gpt-5"],
        repeat=repeat,
        jobs=1,
        output=tmp_path,
        logins=LOGINS,
        harness=harness,
        judge=judge,
    )
    return cast(list[dict[str, object]], summary["trials"])


@pytest.mark.parametrize(
    ("judge", "message"),
    [(None, "needs a judge"), (_scripted_judge("gpt-4.1"), "--allow-same-family-judge")],
)
def test_a_run_without_an_independent_judge_stops_before_the_first_trial(
    tmp_path: Path, judge: Judge | None, message: str
) -> None:
    harness = ReplayDsh({})

    with pytest.raises(StepFailed, match=message):
        _run(tmp_path, harness, judge)

    assert harness.prepared == []


@pytest.mark.parametrize(("judge_model", "opted_out"), [("gpt-4.1", True), ("claude-x-1", False)])
def test_the_trial_record_names_the_judge_and_the_same_family_opt_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, judge_model: str, opted_out: bool
) -> None:
    real_graders = runner.grade_task
    fake_trial_world(monkeypatch)
    monkeypatch.setattr(model_trials.runner, "grade_task", real_graders)

    trials = _run(
        tmp_path,
        ReplayDsh({1: ANSWER}),
        _scripted_judge(judge_model, allow_same_family=opted_out),
    )

    assert trials[0]["outcome"] == "passed"
    assert trials[0]["judge_model"] == judge_model
    assert trials[0]["same_family_judge_allowed"] is opted_out


@pytest.mark.parametrize(("status", "stops"), [(503, False), (401, True)])
def test_a_judge_that_cannot_answer_is_an_infrastructure_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int, stops: bool
) -> None:
    real_graders = runner.grade_task
    fake_trial_world(monkeypatch)
    monkeypatch.setattr(model_trials.runner, "grade_task", real_graders)

    with refusing_upstream(status, "judge-key-canary") as url:
        judge = judge_from_environment(
            {
                "GARDEN_EVAL_JUDGE_URL": url,
                "GARDEN_EVAL_JUDGE_KEY": "judge-key-canary",
                "GARDEN_EVAL_JUDGE_MODEL": "claude-x-1",
            }
        )
        trials = _run(tmp_path, ReplayDsh({1: ANSWER, 2: ANSWER}), judge, repeat=2)

    assert [trial["outcome"] for trial in trials] == ["infrastructure_error"] * 2
    assert f"HTTP {status}" in str(trials[0]["failure_reason"])
    assert str(trials[1]["failure_reason"]).startswith("run_stopped:") is stops
    assert "judge-key-canary" not in json.dumps(trials)


def test_a_real_run_checks_the_judge_settings_before_anything_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_stack(_environ: dict[str, str]) -> None:
        raise AssertionError("the stack must not start")

    monkeypatch.setattr(model_trials.runner, "start_stack", no_stack)

    with pytest.raises(StepFailed, match="GARDEN_EVAL_JUDGE_URL"):
        run_real_model_eval(
            [HOTEL_LIMIT],
            environ={
                "GARDEN_EVAL_UPSTREAM_URL": "http://127.0.0.1:9/v1",
                "GARDEN_EVAL_MODELS": "model-a",
            },
        )


class _AlwaysOnline(ReplayDsh):
    disables_web_tools = False


def test_a_harness_that_cannot_disable_web_tools_refuses_the_task(tmp_path: Path) -> None:
    harness = _AlwaysOnline({})

    with pytest.raises(StepFailed, match="cannot turn web tools off"):
        run_model_trials(
            [replace(DRAFT_ONE_RECEIPT, web_tools_off=True)],
            ["model-a"],
            output=tmp_path,
            harness=harness,
        )

    assert harness.prepared == []


@pytest.mark.parametrize("off", [True, False])
def test_dsh_removes_its_web_tools_only_when_the_task_asks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, off: bool
) -> None:
    entry = tmp_path / "dsh" / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("", encoding="utf-8")

    def which(_name: str, path: str | None = None) -> str:
        return "/usr/bin/node"

    monkeypatch.setattr("evals.harnesses.dsh.shutil.which", which)

    DshHarness().prepare(
        TrialSetup(
            task=replace(DRAFT_ONE_RECEIPT, web_tools_off=off),
            model="model-a",
            portal_url="http://127.0.0.1:9",
            gateway_url="http://127.0.0.1:9",
            acting_token="acting-token",
            home=tmp_path / "home",
            workspace=tmp_path / "workspace",
            environ={"GARDEN_DSH_HOME": str(tmp_path / "dsh")},
        )
    )

    patch = (tmp_path / "home" / ".dsh" / "cordis.patch.yml").read_text(encoding="utf-8")
    assert ("- id: tool-web\n  disabled: true\n" in patch) is off
