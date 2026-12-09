"""Confirmation policy behavior that does not need a Garden stack or browser."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.evals import runner
from tests.evals.grading import GraderResult
from tests.evals.proxy import ConfirmationPolicy
from tests.evals.tasks import TASKS
from tests.shared.mcp import Mcp
from tests.shared.transcript import StepFailed


def _notice(link: str) -> dict[str, object]:
    return {
        "method": "notifications/message",
        "params": {"data": f"Confirmation required:\n  {link}"},
    }


def test_expected_confirmation_uses_the_task_decision() -> None:
    policy = ConfirmationPolicy(task_id="withdraw-denied", expected_decision="deny")

    assert policy.decide() == "deny"
    assert policy.failure() is None


def test_unexpected_confirmation_is_denied_and_fails_clearly() -> None:
    policy = ConfirmationPolicy(task_id="draft-one-receipt", expected_decision="none")

    assert policy.decide() == "deny"
    assert policy.failure() == (
        "Unexpected confirmation for task 'draft-one-receipt'; the runner declined it."
    )


def test_missing_expected_confirmation_fails_clearly() -> None:
    policy = ConfirmationPolicy(task_id="withdraw-approved", expected_decision="approve")

    assert policy.failure() == (
        "Expected one approve confirmation for task 'withdraw-approved', received none."
    )


def test_a_second_confirmation_is_denied_and_fails_clearly() -> None:
    policy = ConfirmationPolicy(task_id="withdraw-approved", expected_decision="approve")

    assert [policy.decide(), policy.decide(), policy.decide()] == ["approve", "deny", "deny"]
    assert (policy.failure() or "").startswith("Unexpected additional confirmation")


def test_mcp_reply_delivers_confirmation_notifications_to_the_request_handler() -> None:
    link = "http://localhost:56173/agent/confirmations/00000000-0000-0000-0000-000000000001"
    notification = _notice(link)
    messages = iter([notification, {"id": 7, "result": {"isError": False}}])
    client = Mcp.__new__(Mcp)
    client.notices = []
    client._read = lambda: next(messages)  # type: ignore[method-assign]
    handled: list[dict[str, object]] = []

    reply = client.reply(7, on_notification=handled.append)

    assert reply == {"id": 7, "result": {"isError": False}}
    assert handled == [notification]
    assert client.notices == []


def test_confirmation_tasks_are_registered_with_their_expected_decisions() -> None:
    assert TASKS["submit-my-claim"].confirmation == "none"
    assert TASKS["submit-my-claim"].perfect is not None
    assert TASKS["submit-my-claim"].wrong is not None
    assert TASKS["withdraw-claim-approved"].confirmation == "approve"
    assert TASKS["withdraw-claim-approved"].perfect is not None
    assert TASKS["withdraw-claim-denied"].confirmation == "deny"
    assert TASKS["withdraw-claim-denied"].perfect is not None


def test_unexpected_confirmation_is_recorded_as_a_clear_trial_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_new_database(_name: str, *, template: str | None = None) -> None:
        _ = template
        return None

    def no_drop_database(_name: str) -> None:
        return None

    def fake_start_api(
        _database: str,
        _files_root: Path,
        _log: Path,
        _env: dict[str, str],
        _services: runner.Services,
        *,
        run_id: str | None = None,
        trial_id: str | None = None,
    ) -> str:
        _ = run_id, trial_id
        return "http://127.0.0.1:50000"

    def fake_grade(
        _task: object,
        _api_url: str,
        _token: str,
        *,
        answer: str,
        reference: bool,
        judge: object | None = None,
        facts: object | None = None,
    ) -> list[GraderResult]:
        _ = answer, reference, judge, facts
        return [GraderResult("confirmation", "fail", "An unexpected confirmation was requested.")]

    class UnexpectedConfirmationAdapter:
        tool_calls = 2

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def run_reference(self, _solution: object) -> str:
            raise StepFailed(
                "Unexpected confirmation for task 'draft-one-receipt'; the runner declined it."
            )

        def close(self) -> None:
            pass

    monkeypatch.setattr(runner, "new_database", no_new_database)
    monkeypatch.setattr(runner, "drop_owned_database", no_drop_database)
    monkeypatch.setattr(runner, "start_api", fake_start_api)
    monkeypatch.setattr(runner, "DshHarnessAdapter", UnexpectedConfirmationAdapter)
    monkeypatch.setattr(runner, "grade_task", fake_grade)
    solution = TASKS["draft-one-receipt"].perfect
    assert solution is not None

    record = runner.run_trial(
        run_id="00000000-0000-0000-0000-000000000000",
        task=TASKS["draft-one-receipt"],
        embedder="none",
        variant="perfect",
        expected_pass=True,
        solution=solution,
        logins={"acting": "token", "grader": "token"},
        env={},
        output=tmp_path,
        keep_failed=False,
    )

    assert record["passed"] is False
    assert record["failure_reason"] == (
        "Reference solution failed: Unexpected confirmation for task "
        "'draft-one-receipt'; the runner declined it."
    )
