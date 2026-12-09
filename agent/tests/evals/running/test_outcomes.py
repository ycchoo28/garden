"""Each outcome kind, driven through the model-run entry point (#53)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import pytest

from evals.harnesses.base import HarnessError
from evals.running.model_trials import print_model_summary, run_model_trials
from evals.tasks import DRAFT_ONE_RECEIPT
from tests.evals.world.trial_world import ReplayDsh, fake_trial_world, refusing_upstream

STREAMS = Path(__file__).parents[1] / "harnesses" / "streams"
LOGINS = {"acting": "acting-token-canary", "grader": "grader-token"}


def _line(**event: object) -> str:
    return json.dumps(event)


def _answer(text: str = "Done.") -> list[str]:
    return [
        _line(type="status", phase="step_end", usage={"totalTokens": 12}),
        _line(type="final", text=text),
    ]


def _failed_request(code: str) -> list[str]:
    return [
        _line(
            type="status",
            phase="turn_end",
            reason={"kind": "error", "error": {"code": code, "message": "upstream said no"}},
        ),
        _line(type="final", text=""),
    ]


def _run(
    tmp_path: Path, harness: ReplayDsh, *, repeat: int
) -> tuple[dict[str, object], list[dict[str, object]], dict[str, object], Path]:
    summary, path = run_model_trials(
        [DRAFT_ONE_RECEIPT],
        ["model-a"],
        repeat=repeat,
        jobs=1,
        run_id="run-test",
        output=tmp_path,
        logins=LOGINS,
        harness=harness,
    )
    trials = cast(list[dict[str, object]], summary["trials"])
    cell = cast(list[dict[str, object]], summary["cells"])[0]
    return summary, trials, cell, path


def test_every_outcome_kind_is_recorded_and_infrastructure_errors_leave_the_pass_rate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_trial_world(monkeypatch, graders_pass=lambda answer: answer != "Wrong.")
    streams: dict[int, Sequence[str]] = {
        1: _answer(),
        2: _answer("Wrong."),
        3: [_line(type="status", phase="step_end", usage={"totalTokens": 999_999})],
        4: _failed_request("SERVER"),
    }
    harness = ReplayDsh(streams, hang={3: 30})

    summary, trials, cell, path = _run(tmp_path, harness, repeat=4)

    assert [trial["outcome"] for trial in trials] == [
        "passed",
        "failed",
        "budget_exceeded",
        "infrastructure_error",
    ]
    assert cell["graded_trials"] == 3
    assert cell["infrastructure_errors"] == 1
    assert cell["pass_rate"] == pytest.approx(1 / 3)
    assert cell["pass_k"] is False
    print_model_summary(summary, path)
    printed = capsys.readouterr().out
    assert "1/3 (33%)" in printed
    for outcome in ("passed", "failed", "budget_exceeded", "infrastructure_error"):
        assert f"1 {outcome}" in printed
    assert "SERVER: upstream said no" in printed


def test_a_cell_with_a_missing_verdict_never_passes_pass_k(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_trial_world(monkeypatch)
    harness = ReplayDsh({1: _answer(), 2: _failed_request("RATE_LIMIT"), 3: _answer()})

    summary, _, cell, _ = _run(tmp_path, harness, repeat=3)

    assert cell["pass_rate"] == 1.0
    assert cell["pass_k"] is False
    assert summary["passed"] is False


@pytest.mark.parametrize(
    ("lines", "reason"),
    [
        (["this is not an event"], "unrecognised dsh event stream"),
        ([_line(type="error", message="dsh could not boot")], "dsh could not boot"),
    ],
)
def test_a_stream_without_an_answer_is_an_infrastructure_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lines: list[str], reason: str
) -> None:
    fake_trial_world(monkeypatch)

    _, trials, cell, _ = _run(tmp_path, ReplayDsh({1: lines}), repeat=1)

    assert trials[0]["outcome"] == "infrastructure_error"
    assert reason in cast(str, trials[0]["failure_reason"])
    assert trials[0]["tokens"] is None
    assert cell["pass_rate"] is None


def test_a_setup_failure_is_an_infrastructure_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_trial_world(monkeypatch)

    # No scripted stream for the first trial: preparing it fails.
    _, trials, _, _ = _run(tmp_path, ReplayDsh({}), repeat=1)

    assert trials[0]["outcome"] == "infrastructure_error"
    assert "Trial setup or dsh execution failed" in cast(str, trials[0]["failure_reason"])
    assert trials[0]["tokens"] is None


@pytest.mark.parametrize(
    ("code", "reason"), [("AUTH", "login failed"), ("QUOTA", "quota exhausted")]
)
def test_a_login_failure_or_exhausted_quota_stops_the_run_and_says_why(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    code: str,
    reason: str,
) -> None:
    fake_trial_world(monkeypatch)
    harness = ReplayDsh({1: _failed_request(code)})

    summary, trials, _, path = _run(tmp_path, harness, repeat=3)

    assert len(harness.prepared) == 1
    assert [trial["outcome"] for trial in trials] == ["infrastructure_error"] * 3
    assert [trial["aborted"] for trial in trials] == [False, True, True]
    assert reason in cast(str, summary["stopped"])
    print_model_summary(summary, path)
    assert f"The run stopped early: {reason}" in capsys.readouterr().out


def test_failed_trials_keep_their_raw_stream_without_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_trial_world(monkeypatch, graders_pass=lambda answer: answer == "Done.")
    leaked = _line(
        type="text",
        text="Authorization: Bearer abcdefgh12345678 acting-token-canary upstream-key-canary",
    )
    harness = ReplayDsh(
        {1: [leaked, *_answer("Wrong.")], 2: _answer()}, upstream_key="upstream-key-canary"
    )

    _, trials, _, _ = _run(tmp_path, harness, repeat=2)

    stream = Path(cast(str, trials[0]["stream_path"])).read_text(encoding="utf-8")
    assert '"type": "final"' in stream
    for secret in ("abcdefgh12345678", "acting-token-canary", "upstream-key-canary"):
        assert secret not in stream
    assert trials[1]["stream_path"] is None


@pytest.mark.parametrize(
    ("status", "body", "expected", "stops"),
    [
        (401, "{}", "login failed", True),
        (429, '{"error": {"code": "insufficient_quota"}}', "quota exhausted", True),
        (503, "{}", "answered HTTP 503", False),
    ],
)
def test_dsh_asks_the_upstream_why_the_gateway_refused(
    status: int, body: str, expected: str, stops: bool
) -> None:
    with refusing_upstream(status, body) as url:
        harness = ReplayDsh({})
        harness.gateway_url = url
        explained = harness.explain(
            HarnessError("SERVER: upstream said no", infrastructure=True), "model-a"
        )

    assert expected in explained.message
    assert explained.stops_run is stops
    assert explained.infrastructure is True


@pytest.mark.parametrize(
    ("recording", "outcome", "calls", "tokens"),
    [
        ("tool_call_and_answer", "passed", 1, 240),
        ("gateway_502", "infrastructure_error", 0, None),
    ],
)
def test_recorded_dsh_streams_replay(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    recording: str,
    outcome: str,
    calls: int,
    tokens: int | None,
) -> None:
    fake_trial_world(monkeypatch)
    lines = (STREAMS / "dsh" / f"{recording}.jsonl").read_text(encoding="utf-8").splitlines()

    _, trials, _, _ = _run(tmp_path, ReplayDsh({1: lines}), repeat=1)

    assert (trials[0]["outcome"], trials[0]["tool_calls"], trials[0]["tokens"]) == (
        outcome,
        calls,
        tokens,
    )
