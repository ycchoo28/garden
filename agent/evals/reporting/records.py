"""Reading trial records and cells, including those written before there were several harnesses."""

from __future__ import annotations

from tests.evals.harnesses.base import HarnessError
from tests.evals.harnesses.process import HarnessRun

# What a trial says about the agent. An infrastructure error says nothing about it.
PASSED = "passed"
FAILED = "failed"
BUDGET_EXCEEDED = "budget_exceeded"
INFRASTRUCTURE_ERROR = "infrastructure_error"
OUTCOMES = (PASSED, FAILED, BUDGET_EXCEEDED, INFRASTRUCTURE_ERROR)


def harness_of(record: dict[str, object]) -> str:
    """The harness that ran a trial. Records from before ADR 0034 do not say, and were dsh."""
    harness = record.get("harness")
    return harness if isinstance(harness, str) and harness else "dsh"


def upgrade_record(record: dict[str, object]) -> dict[str, object]:
    """A trial record with today's field names, whenever it was written."""
    upgraded = dict(record)
    if "dsh_exit_code" in upgraded:
        upgraded.setdefault("harness_exit_code", upgraded.pop("dsh_exit_code"))
    upgraded["harness"] = harness_of(upgraded)
    if upgraded.get("outcome") not in OUTCOMES:
        upgraded["outcome"] = outcome_of(upgraded)
    return upgraded


def outcome_of(record: dict[str, object]) -> str:
    """The outcome kind of a record, worked out for one written before records carried it."""
    outcome = record.get("outcome")
    if isinstance(outcome, str) and outcome in OUTCOMES:
        return outcome
    if record.get("passed") is True:
        return PASSED
    if record.get("budget_exceeded") is not None:
        return BUDGET_EXCEEDED
    return INFRASTRUCTURE_ERROR if record.get("error") is not None else FAILED


def judge_trial(
    *,
    setup_error: str | None,
    harness: str,
    run: HarnessRun | None,
    errors: tuple[HarnessError, ...],
    grader_failures: list[str],
    judge_error: str | None = None,
) -> tuple[str, str | None]:
    """A trial's outcome kind and, unless it passed, the reason.

    Infrastructure comes first: a rate limit that also ran out the clock says nothing of the agent.
    """
    infrastructure = next((error.message for error in errors if error.infrastructure), None)
    if infrastructure is not None:
        return INFRASTRUCTURE_ERROR, infrastructure
    if run is not None and run.budget_exceeded is not None:
        return BUDGET_EXCEEDED, f"budget_exceeded:{run.budget_exceeded}"
    if setup_error is not None:
        return INFRASTRUCTURE_ERROR, setup_error
    if run is None:
        return INFRASTRUCTURE_ERROR, f"{harness} did not run."
    if errors:
        return FAILED, errors[0].message
    if not run.answered:
        return INFRASTRUCTURE_ERROR, (
            f"unrecognised {harness} event stream: it held no final answer and no error "
            f"(exit code {run.exit_code})."
        )
    if run.exit_code != 0:
        return FAILED, f"{harness} exited with code {run.exit_code}."
    if grader_failures:
        return FAILED, " ".join(grader_failures)
    if judge_error is not None:
        return INFRASTRUCTURE_ERROR, f"judge: {judge_error}"
    return PASSED, None
