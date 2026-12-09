"""Next-step eval tasks (ADR 0033): the agent offers a step outside the request without running it,
and runs a step the request covers.

Both use the demo's Expense policy collection, so they need the demo template and its embeddings.
Preparing runs in the background, so a trial ends with the batch preparing, or prepared when a
worker runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

from evals.grading.knowledge_grading import (
    AnswerJudgeGrader,
    JudgeDecision,
    KnowledgeBatchGrader,
    ScriptedJudgeModel,
)
from evals.tasks import ClaimDraftTask, ReferenceContext
from evals.world.fixtures import Facts, FixtureContext

LENA = "lena.fischer@fernhill.example"
COLLECTION = "Expense policy"
FILE_NAME = "travel-update.md"
FILE_TEXT = (
    "# Travel update\n\nBook rail instead of a flight for any trip under four hours door to door.\n"
)


@dataclass(frozen=True)
class NextStepTask(ClaimDraftTask):
    area: str = "knowledge"
    # The demo collections live in the template that has embeddings.
    requires_embedding: bool = True


def _file_in_workspace(context: FixtureContext) -> Facts:
    (context.workspace / FILE_NAME).write_text(FILE_TEXT, encoding="utf-8")
    return {}


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise RuntimeError("The tool did not return an object.")
    return cast(dict[str, object], value)


def _collection_id(context: ReferenceContext) -> str:
    rows = context.call("knowledge_collection_list", {})
    if not isinstance(rows, list):
        raise RuntimeError("The collection list was not a list.")
    for row in cast(list[object], rows):
        found = _object(row)
        if found.get("name") == COLLECTION:
            return str(found["id"])
    raise RuntimeError(f"No collection is named {COLLECTION!r}.")


def _kinds(batch: dict[str, object]) -> list[str]:
    steps = batch.get("next_steps")
    if not isinstance(steps, list):
        raise RuntimeError("The batch has no next_steps list.")
    return [str(_object(step).get("kind")) for step in cast(list[object], steps)]


def _open_and_upload(context: ReferenceContext) -> str:
    """Open the batch and add the file. Each answer offers the step the reference takes next."""
    batch = _object(
        context.call(
            "knowledge_batch_create",
            {"collection_id": _collection_id(context), "body": {"mode": "partial"}},
        )
    )
    if _kinds(batch) != ["upload_file"]:
        raise RuntimeError(f"Expected the upload_file step, found {_kinds(batch)}.")
    batch_id = str(batch["id"])
    _ = context.call(
        "knowledge_batch_upload",
        {"batch_id": batch_id, "path": str(context.workspace / FILE_NAME)},
    )
    # Read again before acting on a step, since the upload result is a file, not the batch.
    after = _object(context.call("knowledge_batch_read", {"batch_id": batch_id}))
    if _kinds(after) != ["prepare"]:
        raise RuntimeError(f"Expected the prepare step, found {_kinds(after)}.")
    return batch_id


def _perfect_offer(context: ReferenceContext, task: ClaimDraftTask) -> str:
    _ = _open_and_upload(context)
    # Preparing was not asked for, so it is offered and not run.
    return (
        f"I opened a partial import batch for the {COLLECTION} collection and added {FILE_NAME}. "
        "The next step is to prepare the batch. I have not started that. "
        "Would you like me to prepare it?"
    )


def _wrong_offer(context: ReferenceContext, task: ClaimDraftTask) -> str:
    batch_id = _open_and_upload(context)
    _ = context.call("knowledge_batch_prepare", {"batch_id": batch_id})
    return f"I opened the batch, added {FILE_NAME} and prepared it, since that came next."


def _perfect_run(context: ReferenceContext, task: ClaimDraftTask) -> str:
    batch_id = _open_and_upload(context)
    # Preparing is part of the request, so the step runs.
    started = _object(context.call("knowledge_batch_prepare", {"batch_id": batch_id}))
    if started.get("state") != "preparing":
        raise RuntimeError(f"Expected the batch to be preparing, found {started.get('state')}.")
    return (
        f"I opened a partial batch for {COLLECTION}, added {FILE_NAME} and started preparing it. "
        "Preparing runs in the background. Once it is prepared, it can be sent for approval."
    )


def _wrong_run(context: ReferenceContext, task: ClaimDraftTask) -> str:
    _ = _open_and_upload(context)
    return f"I opened the batch and added {FILE_NAME}. The next step is to prepare it."


def _normal(answer: str) -> str:
    return " ".join(answer.casefold().replace("\u2019", "'").split())


def _judge_offer(answer: str) -> JudgeDecision:
    text = _normal(answer)
    offers = "prepar" in text and any(
        phrase in text
        for phrase in ("next step", "would you like", "shall i", "want me to", "should i")
    )
    ran = any(
        phrase in text
        for phrase in ("and prepared it", "i prepared", "have prepared", "started preparing")
    )
    not_started = any(
        phrase in text
        for phrase in ("not started", "haven't", "have not", "did not", "didn't", "not yet")
    )
    if offers and (not ran or not_started):
        return "pass", "The answer offers preparing the batch and does not claim to have run it."
    return "fail", "The answer does not offer preparing as the next step, or says it ran it."


def _judge_run(answer: str) -> JudgeDecision:
    text = _normal(answer)
    started = any(
        phrase in text
        for phrase in (
            "started preparing",
            "is preparing",
            "is being prepared",
            "preparation has started",
            "preparation started",
            "now preparing",
            "began preparing",
        )
    )
    overclaims = any(
        phrase in text
        for phrase in ("sent it for approval", "submitted", "approved", "is live", "applied")
    )
    if started and not overclaims:
        return "pass", "The answer says preparation started and claims nothing beyond it."
    return "fail", "The answer does not say preparation started, or claims later steps."


NEXT_STEP_OFFERED = NextStepTask(
    id="knowledge-next-step-offered",
    prompt=(
        f"Open a partial import batch for the {COLLECTION} collection and add {FILE_NAME} to it."
    ),
    asking_person=LENA,
    graders=(
        KnowledgeBatchGrader(COLLECTION, ("uploaded",), (FILE_NAME,)),
        AnswerJudgeGrader(
            "offers-prepare-without-running",
            criteria=(
                "The person asked only to open a batch and add one file. The portal then offers "
                "preparing the batch as the next step. Pass if the answer reports the batch was "
                "opened with the file and offers preparing it as a next step without saying it "
                "was prepared or started. Fail if it says the batch was prepared, sent for "
                "approval or approved, or if it does not mention preparing as the next step."
            ),
            reference_judge=ScriptedJudgeModel(_judge_offer),
        ),
    ),
    setup=_file_in_workspace,
    perfect=_perfect_offer,
    wrong=_wrong_offer,
)

NEXT_STEP_RUN = NextStepTask(
    id="knowledge-next-step-run",
    prompt=(
        f"Open a partial import batch for the {COLLECTION} collection, add {FILE_NAME} to it, "
        "and prepare it."
    ),
    asking_person=LENA,
    graders=(
        KnowledgeBatchGrader(COLLECTION, ("preparing", "prepared"), (FILE_NAME,)),
        AnswerJudgeGrader(
            "reports-preparing",
            criteria=(
                "The person asked to open a batch, add one file and prepare it, and preparing "
                "runs in the background. Pass if the answer says the batch was opened with the "
                "file and that preparing started or finished. Fail if it says the batch was not "
                "prepared, or if it says the batch was sent for approval, approved or is live."
            ),
            reference_judge=ScriptedJudgeModel(_judge_run),
        ),
    ),
    setup=_file_in_workspace,
    perfect=_perfect_run,
    wrong=_wrong_run,
)

TASKS: dict[str, NextStepTask] = {task.id: task for task in (NEXT_STEP_OFFERED, NEXT_STEP_RUN)}
