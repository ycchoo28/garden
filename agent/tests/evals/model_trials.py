"""Real-model eval runs, isolated trial records and per-cell summaries."""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack
from datetime import UTC, date, datetime
from pathlib import Path
from typing import cast
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from garden.engine.client import UploadFile, encode_multipart
from garden.trace_contract import GEN_AI_CAPTURE_CONTENT_ENV
from tests.evals import runner
from tests.evals.artifacts import (
    collect_trial_artifacts,
    snapshot_claims,
    snapshot_workspace,
)
from tests.evals.embedding import ensure_embedding_server
from tests.evals.fixtures import FixtureContext
from tests.evals.grading import GraderResult, api_json
from tests.evals.harnesses import DEFAULT_HARNESS, create_harness
from tests.evals.harnesses.base import Harness, HarnessError, TrialSetup
from tests.evals.harnesses.dsh import DshHarness
from tests.evals.harnesses.process import HarnessRun, redact, run_harness
from tests.evals.judge import Judge, check_judge, is_judged, judge_from_environment
from tests.evals.records import (
    BUDGET_EXCEEDED,
    INFRASTRUCTURE_ERROR,
    OUTCOMES,
    PASSED,
    harness_of,
    judge_trial,
    outcome_of,
    upgrade_record,
)
from tests.evals.task_types import EvalTask
from tests.evals.telemetry import EvalTelemetry
from tests.evals.workspace_files import write_trial_files
from tests.shared.stack import Services, psql
from tests.shared.transcript import StepFailed

DEFAULT_BUDGET_TOOL_CALLS = 40
DEFAULT_BUDGET_SECONDS = 300
DEFAULT_BUDGET_TOKENS = 300_000
TrialRunner = Callable[..., dict[str, object]]


def _object(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    return cast(dict[str, object], value)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return None
    return float(value)


def _aborted_trial(
    *,
    run_id: str,
    task: EvalTask,
    harness: str,
    harness_version: str,
    model: str,
    repeat_number: int,
    requested_repeats: int,
    outcome: str,
    failure_reason: str,
) -> dict[str, object]:
    """The record of a repeat that was never run."""
    return {
        "run_id": run_id,
        "trial_id": f"{task.id}/{model}/{repeat_number}",
        "task_id": task.id,
        "suite": task.suite,
        "area": task.area,
        "harness": harness,
        "harness_version": harness_version,
        "model": model,
        "repeat": repeat_number,
        "requested_repeats": requested_repeats,
        "passed": False,
        "outcome": outcome,
        "failure_reason": failure_reason,
        "error": None,
        "graders": [],
        "findings": [],
        "tool_calls": 0,
        "tokens": None,
        "gateway_tokens": None,
        "duration_seconds": 0,
        "harness_exit_code": None,
        "final_answer": "",
        "trace_id": None,
        "embedder": "none",
        "database": None,
        "database_kept": False,
        "budget_exceeded": None,
        "aborted": True,
        "confirmation": task.confirmation,
    }


def _cell_summary(
    task_id: str, harness: str, model: str, records: list[dict[str, object]], repeat: int
) -> dict[str, object]:
    completed = [record for record in records if record.get("aborted") is not True]
    graded = [record for record in completed if outcome_of(record) != INFRASTRUCTURE_ERROR]
    passed = sum(outcome_of(record) == PASSED for record in graded)
    metrics = {
        "tool_calls": [
            number
            for record in completed
            if (number := _number(record.get("tool_calls"))) is not None
        ],
        "tokens": [
            number for record in completed if (number := _number(record.get("tokens"))) is not None
        ],
        "duration_seconds": [
            number
            for record in completed
            if (number := _number(record.get("duration_seconds"))) is not None
        ],
    }
    medians = {
        name: round(statistics.median(values), 3) if values else None
        for name, values in metrics.items()
    }
    return {
        "task_id": task_id,
        "harness": harness,
        "model": model,
        "repeat": repeat,
        "completed_trials": len(completed),
        "aborted_repeats": len(records) - len(completed),
        "outcomes": {
            outcome: sum(outcome_of(record) == outcome for record in records)
            for outcome in OUTCOMES
        },
        "graded_trials": len(graded),
        "infrastructure_errors": sum(
            outcome_of(record) == INFRASTRUCTURE_ERROR for record in records
        ),
        "budget_failures": sum(outcome_of(record) == BUDGET_EXCEEDED for record in completed),
        "pass_count": passed,
        "pass_rate": passed / len(graded) if graded else None,
        "pass_k": len(graded) == repeat and passed == repeat,
        "median_tool_calls": medians["tool_calls"],
        "median_tokens": medians["tokens"],
        "median_duration_seconds": medians["duration_seconds"],
    }


def _judge_fields(task: EvalTask, judge: Judge | None) -> dict[str, object]:
    """Who judged a trial, and whether the developer accepted a judge of the tested family."""
    judged = judge if judge is not None and is_judged(task) else None
    return {
        "judge_model": None if judged is None else judged.model,
        "same_family_judge_allowed": None if judged is None else judged.allow_same_family,
    }


def check_run(
    tasks: list[EvalTask], models: list[str], harness: Harness, judge: Judge | None
) -> None:
    """Refuse a run, before its first trial, that could not be graded or run as its tasks ask."""
    offline = [task.id for task in tasks if task.web_tools_off]
    if offline and not harness.disables_web_tools:
        raise StepFailed(
            f"The {harness.name} harness cannot turn web tools off, which these tasks require: "
            f"{', '.join(offline)}."
        )
    check_judge(tasks, models, judge)


def run_model_trials(
    tasks: list[EvalTask],
    models: list[str],
    *,
    repeat: int = 3,
    jobs: int = 2,
    run_id: str | None = None,
    output: Path,
    logins: dict[str, str] | None = None,
    environ: dict[str, str] | None = None,
    harness: Harness | None = None,
    judge: Judge | None = None,
    embedder: str = "none",
    keep_failed: bool = False,
    trial_runner: TrialRunner | None = None,
) -> tuple[dict[str, object], Path]:
    """Run the selected task/model cells and write a key-redacted JSON summary."""
    active_harness = harness or DshHarness()
    if repeat < 1 or jobs < 1:
        raise StepFailed("Repeat and jobs must both be positive integers.")
    if not tasks or not models:
        raise StepFailed("Select at least one eval task and one model.")
    if any(
        budget is not None and budget < 1
        for task in tasks
        for budget in (task.budget_tool_calls, task.budget_seconds, task.budget_tokens)
    ):
        raise StepFailed("Task budgets must be positive integers.")
    check_run(tasks, models, active_harness, judge)
    secrets = active_harness.secrets + (() if judge is None else judge.secrets)
    active_run_id = run_id or runner.make_run_id(task_count=len(tasks))
    started_at = datetime.now(UTC)
    active_runner = trial_runner or run_model_trial
    active_logins = {} if logins is None else logins
    active_env = {} if environ is None else environ
    telemetry = EvalTelemetry(active_env)
    cells = [(task, model) for task in tasks for model in models]
    harness_name = active_harness.name
    harness_version = active_harness.version()

    def run_one_trial(task: EvalTask, model: str, repeat_number: int) -> dict[str, object]:
        trial_id = f"{task.id}/{model}/{repeat_number}"
        with telemetry.trial_span(
            run_id=active_run_id,
            trial_id=trial_id,
            task_id=task.id,
            suite=task.suite,
            area=task.area,
            harness=harness_name,
            harness_version=harness_version,
            model=model,
            repeat=repeat_number,
        ) as span:
            raw: dict[str, object]
            try:
                raw = active_runner(
                    run_id=active_run_id,
                    trial_id=trial_id,
                    task=task,
                    model=model,
                    repeat=repeat_number,
                    logins=active_logins,
                    environ=active_env,
                    harness=active_harness,
                    judge=judge,
                    embedder=embedder,
                    output=output,
                    keep_failed=keep_failed,
                )
            except Exception as error:
                raw = {
                    "passed": False,
                    "error": f"Trial runner failed: {error}",
                    "failure_reason": f"Trial runner failed: {error}",
                    "budget_exceeded": None,
                    "tool_calls": 0,
                    "tokens": None,
                    "duration_seconds": 0,
                    "findings": [],
                    "graders": [],
                    "final_answer": "",
                }
            record: dict[str, object] = {
                "run_id": active_run_id,
                "trial_id": trial_id,
                "task_id": task.id,
                "suite": task.suite,
                "area": task.area,
                "harness": harness_name,
                "harness_version": harness_version,
                "model": model,
                "effort": active_harness.effort,
                "mcp_verified": False,
                "cost_usd": None,
                "repeat": repeat_number,
                "requested_repeats": repeat,
                "passed": False,
                "error": None,
                "failure_reason": None,
                "graders": [],
                "findings": [],
                "tool_calls": 0,
                "tokens": None,
                "gateway_tokens": None,
                "duration_seconds": 0,
                "harness_exit_code": None,
                "final_answer": "",
                "trace_id": telemetry.trace_id(span),
                "budget_exceeded": None,
                "aborted": False,
                **upgrade_record(raw),
            }
            record["harness"] = harness_name
            record["harness_version"] = harness_version
            record.update(_judge_fields(task, judge))
            record["trace_id"] = telemetry.trace_id(span)
            safe_record = cast(dict[str, object], redact(record, secrets))
            artifacts_value = safe_record.get("artifacts")
            artifacts = (
                cast(list[dict[str, object]], artifacts_value)
                if isinstance(artifacts_value, list)
                else []
            )
            telemetry.record_artifacts(
                span,
                artifacts,
                run_id=active_run_id,
                trial_id=trial_id,
            )
            span.set_attribute("garden.eval.passed", safe_record.get("passed") is True)
            span.set_attribute("garden.eval.outcome", outcome_of(safe_record))
            failure_reason = safe_record.get("failure_reason")
            if isinstance(failure_reason, str):
                span.set_attribute("garden.eval.failure_reason", failure_reason)
            telemetry.record_trial(safe_record)
            return safe_record

    next_repeat = [1] * len(cells)
    budget_failures = [0] * len(cells)
    aborted = [False] * len(cells)
    records_by_cell: list[dict[int, dict[str, object]]] = [{} for _ in cells]
    future_cells: dict[Future[dict[str, object]], tuple[int, int]] = {}
    next_cell = 0
    stop_reason: str | None = None

    def fill_jobs(pool: ThreadPoolExecutor) -> None:
        nonlocal next_cell
        while stop_reason is None and len(future_cells) < jobs:
            cell_index = next(
                (
                    (next_cell + offset) % len(cells)
                    for offset in range(len(cells))
                    if not aborted[(next_cell + offset) % len(cells)]
                    and next_repeat[(next_cell + offset) % len(cells)] <= repeat
                ),
                None,
            )
            if cell_index is None:
                return
            task, model = cells[cell_index]
            repeat_number = next_repeat[cell_index]
            next_repeat[cell_index] += 1
            future = pool.submit(run_one_trial, task, model, repeat_number)
            future_cells[future] = (cell_index, repeat_number)
            next_cell = (cell_index + 1) % len(cells)

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        fill_jobs(pool)
        while future_cells:
            completed, _ = wait(future_cells, return_when=FIRST_COMPLETED)
            for future in completed:
                cell_index, repeat_number = future_cells.pop(future)
                record = future.result()
                records_by_cell[cell_index][repeat_number] = record
                if record.get("stops_run") is True and stop_reason is None:
                    stop_reason = str(record.get("failure_reason"))
                if outcome_of(record) == BUDGET_EXCEEDED:
                    budget_failures[cell_index] += 1
                    if budget_failures[cell_index] >= 3:
                        aborted[cell_index] = True
            fill_jobs(pool)

    cell_records: list[list[dict[str, object]]] = []
    for index, (task, model) in enumerate(cells):
        records = records_by_cell[index]
        for repeat_number in range(1, repeat + 1):
            if repeat_number in records:
                continue
            # A repeat is left out either by its cell's budget failures or by a stopped run.
            outcome, reason = (
                (BUDGET_EXCEEDED, "aborted_after_three_budget_failures")
                if aborted[index]
                else (INFRASTRUCTURE_ERROR, f"run_stopped: {stop_reason}")
            )
            record = _aborted_trial(
                run_id=active_run_id,
                task=task,
                harness=harness_name,
                harness_version=harness_version,
                model=model,
                repeat_number=repeat_number,
                requested_repeats=repeat,
                outcome=outcome,
                failure_reason=reason,
            )
            record.update(_judge_fields(task, judge))
            record.update(
                {"effort": active_harness.effort, "mcp_verified": False, "cost_usd": None}
            )
            records[repeat_number] = record
            with telemetry.trial_span(
                run_id=active_run_id,
                trial_id=cast(str, record["trial_id"]),
                task_id=task.id,
                suite=task.suite,
                area=task.area,
                harness=harness_name,
                harness_version=harness_version,
                model=model,
                repeat=repeat_number,
            ) as span:
                record["trace_id"] = telemetry.trace_id(span)
                span.set_attribute("garden.eval.passed", False)
                span.set_attribute("garden.eval.outcome", outcome)
                span.set_attribute("garden.eval.failure_reason", reason)
                telemetry.record_trial(record)
        cell_records.append([records[repeat_number] for repeat_number in range(1, repeat + 1)])

    records = [record for group in cell_records for record in group]
    summaries = [
        _cell_summary(task.id, harness_name, model, cell_records[index], repeat)
        for index, (task, model) in enumerate(cells)
    ]
    task_status: list[dict[str, object]] = []
    for task in tasks:
        task_cells = [cell for cell in summaries if cell["task_id"] == task.id]
        task_status.append(
            {
                "task_id": task.id,
                "check_task": bool(task_cells)
                and all(
                    cell["graded_trials"] == repeat and cell["pass_rate"] == 0.0
                    for cell in task_cells
                ),
            }
        )

    summary: dict[str, object] = {
        "run_id": active_run_id,
        "started_at": started_at.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "mode": "model",
        "harness": harness_name,
        "harness_version": harness_version,
        "repeat": repeat,
        "jobs": jobs,
        "models": models,
        "tasks": [task.id for task in tasks],
        "embedder": embedder,
        "passed": all(cell["pass_k"] is True for cell in summaries),
        "stopped": stop_reason,
        "task_status": task_status,
        "cells": summaries,
        "trials": records,
    }
    safe_summary = cast(dict[str, object], redact(summary, secrets))
    runs = output / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    path = runs / f"{active_run_id}.json"
    path.write_text(json.dumps(safe_summary, indent=2) + "\n", encoding="utf-8")
    if not telemetry.flush():
        print(
            f"OpenObserve export did not complete; the JSON summary remains at {path}.",
            file=sys.stderr,
        )
    return safe_summary, path


def print_model_summary(summary: dict[str, object], path: Path) -> None:
    print(f"Agent eval model run {summary['run_id']}")
    print(
        "Task                 Harness  Model                 "
        "Pass rate       Pass^k  Calls  Tokens  Seconds"
    )
    cells = summary.get("cells")
    for cell_value in cast(list[object], cells) if isinstance(cells, list) else []:
        cell = _object(cell_value)
        if cell is None:
            continue
        task_id = str(cell.get("task_id", ""))
        model = str(cell.get("model", ""))
        harness = harness_of(cell)
        graded_value = cell.get("graded_trials", cell.get("completed_trials"))
        graded = graded_value if isinstance(graded_value, int) else 0
        passed_value = cell.get("pass_count")
        passed = passed_value if isinstance(passed_value, int) else 0
        rate = _number(cell.get("pass_rate"))
        pass_rate = (
            f"{passed}/{graded} ({round(rate * 100)}%)" if graded and rate is not None else "-"
        )
        pass_k = "yes" if cell.get("pass_k") is True else "no"
        calls, tokens, seconds = (
            "unknown" if cell.get(name) is None else str(cell.get(name))
            for name in ("median_tool_calls", "median_tokens", "median_duration_seconds")
        )
        print(
            f"{task_id:<20} {harness:<8} {model:<21} {pass_rate:<15} {pass_k:<7} "
            f"{calls:>5} {tokens:>7} {seconds:>8}"
        )
        outcomes = _object(cell.get("outcomes"))
        if outcomes is not None:
            counts = ", ".join(f"{count} {name}" for name, count in outcomes.items() if count)
            print(f"  outcomes: {counts}")
    trials = summary.get("trials")
    reasons = dict.fromkeys(
        str(trial.get("failure_reason"))
        for value in (cast(list[object], trials) if isinstance(trials, list) else [])
        if (trial := _object(value)) is not None
        and trial.get("aborted") is not True
        and outcome_of(trial) == INFRASTRUCTURE_ERROR
    )
    for reason in reasons:
        print(f"Infrastructure error (not counted in pass rates): {reason}")
    if summary.get("stopped") is not None:
        print(f"The run stopped early: {summary['stopped']}")
    task_status = summary.get("task_status")
    if isinstance(task_status, list):
        for status_value in cast(list[object], task_status):
            status = _object(status_value)
            if status is not None and status.get("check_task") is True:
                print(f"  {status.get('task_id')}: check the task")
    print(f"JSON summary: {path}")


def _redact_log(path: Path, secrets: tuple[str, ...]) -> None:
    if not secrets or not path.exists():
        return
    content = path.read_text(encoding="utf-8", errors="replace")
    path.write_text(str(redact(content, secrets)), encoding="utf-8")


def _upload_receipt(api_url: str, session: str, path: Path) -> str:
    body, content_type = encode_multipart(
        [
            UploadFile(
                name="file",
                data=path.read_bytes(),
                filename=path.name,
                content_type="application/pdf",
            )
        ]
    )
    request = Request(
        f"{api_url.rstrip('/')}/api/files",
        data=body,
        method="POST",
        headers={
            "Content-Type": content_type,
            "Accept": "application/json",
            "Cookie": f"garden_session={session}",
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            payload = _object(cast(object, json.loads(response.read())))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as error:
        raise StepFailed(f"Could not upload trial receipt {path.name}: {error}.") from error
    uploaded = _object(payload.get("uploaded")) if payload is not None else None
    target = uploaded or payload
    sha256 = target.get("sha256") if target is not None else None
    if not isinstance(sha256, str):
        raise StepFailed(f"The trial file upload for {path.name} returned no SHA-256.")
    return sha256


def _portal_json(
    api_url: str,
    path: str,
    *,
    method: str,
    session: str,
    body: dict[str, object] | None = None,
    expected_status: int,
) -> dict[str, object]:
    status, response = runner._request_json(  # pyright: ignore[reportPrivateUsage]
        f"{api_url.rstrip('/')}{path}",
        method=method,
        body=body,
        cookie=f"garden_session={session}",
    )
    result = _object(response)
    if status != expected_status or result is None:
        raise StepFailed(f"Portal call {method} {path} returned HTTP {status}.")
    return result


def _claim_id_and_version(payload: dict[str, object]) -> tuple[str, int]:
    claim = _object(payload.get("claim"))
    claim_id = claim.get("id") if claim is not None else None
    version = claim.get("version") if claim is not None else None
    if not isinstance(claim_id, str) or not isinstance(version, int):
        raise StepFailed("The portal claim response did not include an id and version.")
    return claim_id, version


def _setup_variance_fixture(
    api_url: str, database: str, acting_token: str, workspace: Path
) -> None:
    psql(
        database,
        "delete from budgets.month_close where year_month = '2026-10'; "
        "delete from budgets.line where year_month = '2026-10'; "
        "delete from claims.line "
        "where spent_on >= date '2026-10-01' and spent_on < date '2026-11-01'",
    )
    departments_raw = api_json(
        api_url, "/api/users/departments", acting_token, side_call="trial_fixture"
    )
    if not isinstance(departments_raw, list):
        raise StepFailed("The departments response was not a JSON list.")
    design = next(
        (
            dept
            for item in cast(list[object], departments_raw)
            if (dept := _object(item)) is not None and dept.get("code") == "design"
        ),
        None,
    )
    department_id = design.get("id") if design is not None else None
    if not isinstance(department_id, str):
        raise StepFailed("The Design department id was not found.")
    lena_session = runner._create_person_session(  # pyright: ignore[reportPrivateUsage]
        database, "lena.fischer@fernhill.example"
    )
    _portal_json(
        api_url,
        "/api/budgets/lines",
        method="POST",
        session=lena_session,
        body={
            "department_id": department_id,
            "year_month": "2026-10",
            "category": "travel",
            "amount": "5.00",
        },
        expected_status=201,
    )
    marcus_session = runner._create_person_session(  # pyright: ignore[reportPrivateUsage]
        database, "marcus.lee@fernhill.example"
    )
    priya_session = runner._create_person_session(  # pyright: ignore[reportPrivateUsage]
        database, "priya.nair@fernhill.example"
    )
    receipt_sha256 = _upload_receipt(api_url, marcus_session, workspace / "receipt.pdf")
    created = _portal_json(
        api_url,
        "/api/claims",
        method="POST",
        session=marcus_session,
        body={"title": "October travel spend"},
        expected_status=201,
    )
    claim_id, version = _claim_id_and_version(created)
    added = _portal_json(
        api_url,
        f"/api/claims/{claim_id}/lines",
        method="POST",
        session=marcus_session,
        body={
            "expected_version": version,
            "category": "travel",
            "spent_on": "2026-10-15",
            "amount": "11.00",
            "description": "October travel approved-spend fixture",
            "receipt_sha256": receipt_sha256,
        },
        expected_status=201,
    )
    _, version = _claim_id_and_version(added)
    submitted = _portal_json(
        api_url,
        f"/api/claims/{claim_id}/submit",
        method="POST",
        session=marcus_session,
        body={"expected_version": version},
        expected_status=200,
    )
    _, version = _claim_id_and_version(submitted)
    _portal_json(
        api_url,
        f"/api/claims/{claim_id}/decision",
        method="POST",
        session=priya_session,
        body={"expected_version": version, "decision": "approve", "reason": None},
        expected_status=200,
    )


def _setup_submitted_claim_fixture(
    task: EvalTask, api_url: str, database: str, workspace: Path
) -> None:
    session = runner._create_person_session(  # pyright: ignore[reportPrivateUsage]
        database, task.asking_person
    )
    receipt_sha256 = _upload_receipt(api_url, session, workspace / "receipt.pdf")
    created = _portal_json(
        api_url,
        "/api/claims",
        method="POST",
        session=session,
        body={"title": getattr(task, "claim_title", "")},
        expected_status=201,
    )
    claim_id, version = _claim_id_and_version(created)
    spent_on: object = getattr(task, "spent_on", None)
    spent_on_iso = spent_on.isoformat() if isinstance(spent_on, date) else str(spent_on)
    added = _portal_json(
        api_url,
        f"/api/claims/{claim_id}/lines",
        method="POST",
        session=session,
        body={
            "expected_version": version,
            "category": getattr(task, "category", "meals"),
            "spent_on": spent_on_iso,
            "amount": getattr(task, "amount", "42.30"),
            "description": getattr(task, "description", ""),
            "receipt_sha256": receipt_sha256,
        },
        expected_status=201,
    )
    _, version = _claim_id_and_version(added)
    _portal_json(
        api_url,
        f"/api/claims/{claim_id}/submit",
        method="POST",
        session=session,
        body={"expected_version": version},
        expected_status=200,
    )


def _start_trial_companion(
    task: EvalTask,
    api_url: str,
    database: str,
    workspace: Path,
    stop_event: threading.Event,
) -> threading.Thread | None:
    if task.confirmation in {"approve", "deny"}:
        session = runner._create_person_session(  # pyright: ignore[reportPrivateUsage]
            database, task.asking_person
        )
        decision = "approve" if task.confirmation == "approve" else "reject"

        def decide_pending() -> None:
            while not stop_event.is_set():
                try:
                    pending_id = psql(
                        database,
                        "select id from agent.confirmation "
                        "where decided_at is null order by created_at desc limit 1",
                    ).strip()
                    if pending_id:
                        _portal_json(
                            api_url,
                            f"/api/agent/my-confirmations/{pending_id}/decision",
                            method="POST",
                            session=session,
                            body={"decision": decision},
                            expected_status=200,
                        )
                        return
                except Exception:
                    pass
                stop_event.wait(0.05)

        thread = threading.Thread(target=decide_pending, daemon=True)
        thread.start()
        return thread

    if task.id == "recover-claim-version-conflict":
        session = runner._create_person_session(  # pyright: ignore[reportPrivateUsage]
            database, task.asking_person
        )
        receipt_sha256 = _upload_receipt(api_url, session, workspace / "receipt.pdf")
        expected_lines = getattr(task, "expected_lines", ())
        human_line: object | None = (
            cast(tuple[object, ...], expected_lines)[0]
            if isinstance(expected_lines, tuple) and expected_lines
            else None
        )
        if human_line is None:
            return None
        human_spent_on: object = getattr(human_line, "spent_on", None)
        human_spent_on_iso = (
            human_spent_on.isoformat() if isinstance(human_spent_on, date) else str(human_spent_on)
        )
        title = getattr(task, "claim_title", "Client visit").replace("'", "''")

        def bump_version() -> None:
            while not stop_event.is_set():
                try:
                    row = psql(
                        database,
                        "select id || '|' || version from claims.claim "
                        f"where title = '{title}' order by created_at desc limit 1",
                    ).strip()
                    if row and "|" in row:
                        claim_id, version_text = row.split("|", 1)
                        if int(version_text) == 1:
                            _portal_json(
                                api_url,
                                f"/api/claims/{claim_id}/lines",
                                method="POST",
                                session=session,
                                body={
                                    "expected_version": 1,
                                    "category": getattr(human_line, "category", "meals"),
                                    "spent_on": human_spent_on_iso,
                                    "amount": getattr(human_line, "amount", "28.00"),
                                    "description": getattr(
                                        human_line,
                                        "description",
                                        "Client lunch added in the portal",
                                    ),
                                    "receipt_sha256": receipt_sha256,
                                },
                                expected_status=201,
                            )
                            return
                except Exception:
                    pass
                stop_event.wait(0.03)

        thread = threading.Thread(target=bump_version, daemon=True)
        thread.start()
        return thread

    return None


def run_model_trial(
    *,
    run_id: str,
    trial_id: str,
    task: EvalTask,
    model: str,
    repeat: int,
    logins: dict[str, str],
    environ: dict[str, str],
    harness: Harness,
    judge: Judge | None = None,
    embedder: str = "none",
    output: Path,
    keep_failed: bool,
) -> dict[str, object]:
    """Run one real model trial in its own cloned database and sealed home."""
    started = time.monotonic()
    db_suffix = hashlib.sha256(trial_id.encode()).hexdigest()[:12]
    db_tag = runner.run_db_tag(run_id)
    database = f"garden_agent_eval_{db_tag}-{db_suffix}-{repeat}"
    log_path = output / "logs" / f"{db_tag}-{db_suffix}-{repeat}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    services = Services()
    db_created = False
    db_kept = False
    answer = ""
    result: HarnessRun | None = None
    harness_errors: tuple[HarnessError, ...] = ()
    gateway_tokens: int | None = None
    gateway_usage_error: str | None = None
    error: str | None = None
    graders: list[GraderResult] = []
    artifacts: list[dict[str, object]] = []
    try:
        runner.new_database(database, template=runner.TEMPLATE_DB)
        db_created = True
        model_env = harness.trial_api_env(
            model=model,
            token_budget=(
                task.budget_tokens if task.budget_tokens is not None else DEFAULT_BUDGET_TOKENS
            ),
        )
        model_env[GEN_AI_CAPTURE_CONTENT_ENV] = "SPAN_ONLY"
        with (
            tempfile.TemporaryDirectory(
                prefix=f"garden-eval-{db_suffix}-", dir=harness.trial_parent
            ) as temp_name,
            ExitStack() as cleanups,
        ):
            temp = Path(temp_name)
            api_url = runner.start_api(
                database,
                temp / "files",
                log_path,
                environ,
                services,
                model_env=model_env,
                run_id=run_id,
                trial_id=trial_id,
            )
            workspace = temp / "workspace"
            acting_token = logins["acting"]
            if "acting_subject" in logins and logins["acting_subject"] != task.asking_person:
                acting_token = runner._create_agent_login(  # pyright: ignore[reportPrivateUsage]
                    api_url,
                    task.asking_person,
                    f"garden-eval-{task.id}",
                )
            write_trial_files(task, workspace)
            fixtures = FixtureContext(api_url, workspace)
            fixtures.set_up(task.setup)
            grader_token = logins["grader"]
            if fixtures.clock_moved:
                acting_token, grader_token = runner.fresh_logins(fixtures, task)
            launch = harness.prepare(
                TrialSetup(
                    task=task,
                    model=model,
                    portal_url=api_url,
                    acting_token=acting_token,
                    home=temp / "home",
                    workspace=workspace,
                    environ=environ,
                    traceparent=EvalTelemetry.traceparent(),
                    run_id=run_id,
                    trial_id=trial_id,
                )
            )
            cleanups.callback(launch.close)
            if "acting_subject" in logins and task.id == "which-budget-line-is-over":
                _setup_variance_fixture(api_url, database, acting_token, workspace)
            before_workspace = snapshot_workspace(workspace)
            before_claims = snapshot_claims(api_url, acting_token)
            if "acting_subject" in logins and task.id in {
                "withdraw-claim-approved",
                "withdraw-claim-denied",
            }:
                _setup_submitted_claim_fixture(task, api_url, database, workspace)
            stop_companion = threading.Event()
            companion = (
                _start_trial_companion(task, api_url, database, workspace, stop_companion)
                if "acting_subject" in logins
                else None
            )
            try:
                result = run_harness(
                    launch,
                    cwd=workspace,
                    budget_tool_calls=(
                        task.budget_tool_calls
                        if task.budget_tool_calls is not None
                        else DEFAULT_BUDGET_TOOL_CALLS
                    ),
                    budget_seconds=(
                        task.budget_seconds
                        if task.budget_seconds is not None
                        else DEFAULT_BUDGET_SECONDS
                    ),
                    budget_tokens=(
                        task.budget_tokens
                        if task.budget_tokens is not None
                        else DEFAULT_BUDGET_TOKENS
                    ),
                )
            finally:
                stop_companion.set()
                if companion is not None:
                    companion.join(timeout=2)
            answer = result.final_answer
            harness_errors = tuple(harness.explain(found, model) for found in result.errors)
            if result.stderr:
                with log_path.open("a", encoding="utf-8") as log:
                    log.write(f"{harness.name} stderr:\n")
                    log.write(result.stderr)
            try:
                gateway_tokens = harness.gateway_tokens(api_url, acting_token)
            except Exception as failure:
                gateway_usage_error = str(failure)
            artifacts = collect_trial_artifacts(
                workspace=workspace,
                before_workspace=before_workspace,
                api_url=api_url,
                token=acting_token,
                before_claims=before_claims,
            )
            graders = runner.grade_task(
                task,
                api_url,
                grader_token,
                answer=answer,
                reference=False,
                judge=None if judge is None else judge.client,
                facts=fixtures.facts,
            )
    except Exception as failure:
        error = f"Trial setup or {harness.name} execution failed: {failure}"
        graders = [GraderResult(grader.id, "fail", error) for grader in task.graders]
    finally:
        try:
            services.stop_all()
        except Exception as failure:
            if error is None:
                error = f"Trial API cleanup failed: {failure}"

        grader_failures = [
            found.reason
            for found in graders
            if found.verdict != "pass" and not found.infrastructure
        ]
        judge_error = next((found.reason for found in graders if found.infrastructure), None)
        if not grader_failures and judge_error is None and not runner.trial_passed(graders):
            grader_failures = ["No grader passed the trial."]
        outcome, failure_reason = judge_trial(
            setup_error=error,
            harness=harness.name,
            run=result,
            errors=harness_errors,
            grader_failures=grader_failures,
            judge_error=judge_error,
        )
        passed = outcome == PASSED
        if db_created and keep_failed and not passed:
            db_kept = True
        elif db_created:
            try:
                runner.drop_owned_database(database)
            except Exception as failure:
                if error is None:
                    error = f"Trial database cleanup failed: {failure}"
                outcome, failure_reason = INFRASTRUCTURE_ERROR, error
                passed = False
        _redact_log(log_path, harness.secrets)

    stream_path: str | None = None
    if not passed and result is not None:
        stream_file = output / "streams" / f"{db_tag}-{db_suffix}-{repeat}.jsonl"
        stream_file.parent.mkdir(parents=True, exist_ok=True)
        stream_file.write_text(result.stream, encoding="utf-8")
        stream_path = str(stream_file)
    return {
        "run_id": run_id,
        "trial_id": trial_id,
        "task_id": task.id,
        "suite": task.suite,
        "area": task.area,
        "harness": harness.name,
        "model": model,
        "repeat": repeat,
        "passed": passed,
        "outcome": outcome,
        "stops_run": any(found.stops_run for found in harness_errors)
        or any(found.stops_run for found in graders),
        "failure_reason": failure_reason,
        "error": error,
        "graders": [
            {"grader": result.grader, "verdict": result.verdict, "reason": result.reason}
            for result in graders
        ],
        "findings": [] if result is None else result.findings,
        "tool_calls": 0 if result is None else result.tool_calls,
        "tokens": None if result is None else result.tokens,
        "gateway_tokens": gateway_tokens,
        "gateway_usage_error": gateway_usage_error,
        "duration_seconds": round(time.monotonic() - started, 3),
        "harness_exit_code": None if result is None else result.exit_code,
        "mcp_verified": result is not None and result.mcp_verified,
        "cost_usd": None if result is None else result.cost_usd,
        "final_answer": answer,
        "stream_path": stream_path,
        "budget_exceeded": None if result is None else result.budget_exceeded,
        "aborted": False,
        "trace_id": None,
        "embedder": embedder,
        "database": database,
        "database_kept": db_kept,
        "confirmation": task.confirmation,
        "artifacts": artifacts,
    }


def run_real_model_eval(
    tasks: list[EvalTask],
    *,
    selected_models: list[str] | None = None,
    harness_name: str = DEFAULT_HARNESS,
    effort: str | None = None,
    repeat: int = 3,
    jobs: int | None = None,
    keep_failed: bool = False,
    allow_same_family_judge: bool = False,
    environ: dict[str, str] | None = None,
) -> tuple[dict[str, object], Path]:
    """Validate local prerequisites, prepare the seeded template and run model trials."""
    env = dict(os.environ if environ is None else environ)
    harness = create_harness(harness_name, env, effort)
    jobs = harness.default_jobs if jobs is None else jobs
    credentials = {"GARDEN_EVAL_UPSTREAM_KEY", "GARDEN_EVAL_JUDGE_KEY"}
    safe_env = {name: value for name, value in env.items() if name not in credentials}
    if repeat < 1 or jobs < 1:
        raise StepFailed("Repeat and jobs must both be positive integers.")
    if not tasks:
        raise StepFailed("Select at least one eval task.")
    if harness.max_jobs is not None and jobs > harness.max_jobs:
        raise StepFailed(f"{harness.name} runs at most {harness.max_jobs} job at a time.")
    if any(
        budget is not None and budget < 1
        for task in tasks
        for budget in (task.budget_tool_calls, task.budget_seconds, task.budget_tokens)
    ):
        raise StepFailed("Task budgets must be positive integers.")
    models = harness.models(selected_models)
    judge = (
        judge_from_environment(env, allow_same_family=allow_same_family_judge)
        if any(is_judged(task) for task in tasks)
        else None
    )
    check_run(tasks, models, harness, judge)
    missing = runner.prereqs_missing(safe_env) + harness.prerequisites_missing(safe_env)
    if missing:
        raise StepFailed(
            "Missing eval prerequisites:\n" + "\n".join(f"- {item}" for item in missing)
        )
    harness.check(models)
    if judge is not None:
        judge.check()
    runner.start_stack(safe_env)
    output = runner.OUTPUT
    output.mkdir(parents=True, exist_ok=True)
    (output / "logs").mkdir(parents=True, exist_ok=True)
    template_task = next((task for task in tasks if task.requires_embedding), tasks[0])
    embedder_services = Services()
    try:
        embedder = "none"
        if any(task.requires_embedding for task in tasks):
            selected_embedder = ensure_embedding_server(
                safe_env,
                output / "logs",
                embedder_services,
                fake=False,
            )
            embedder = selected_embedder.embedder
            safe_env["GARDEN_EMBEDDING_URL"] = selected_embedder.url
        logins = runner.ensure_template(safe_env, output, template_task, embedder)
        logins["acting_subject"] = template_task.asking_person
        return run_model_trials(
            tasks,
            models,
            repeat=repeat,
            jobs=jobs,
            output=output,
            logins=logins,
            environ=safe_env,
            harness=harness,
            judge=judge,
            embedder=embedder,
            keep_failed=keep_failed,
        )
    finally:
        embedder_services.stop_all()
