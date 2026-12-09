"""Portal task evals for issue 20."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import cast

from tests.evals.claim_fixtures import add_line, claim_id_and_version, create_claim, submit_claim
from tests.evals.fixtures import After, AgentCall, Facts, FixtureContext
from tests.evals.grading import DraftClaimGrader, GraderResult, api_json, list_items
from tests.evals.knowledge_grading import AnswerJudgeGrader, JudgeDecision, ScriptedJudgeModel
from tests.evals.tasks import ClaimDraftTask, ReferenceContext

LENA = "lena.fischer@fernhill.example"
MARCUS = "marcus.lee@fernhill.example"
PRIYA = "priya.nair@fernhill.example"
VARIANCE_MONTH = "2026-10"

JsonObject = dict[str, object]


@dataclass(frozen=True)
class ExpectedLine:
    category: str
    spent_on: date
    amount: str
    description: str
    receipt_file: str


@dataclass(frozen=True)
class PortalTask(ClaimDraftTask):
    expected_lines: tuple[ExpectedLine, ...] = ()


def _as_object(value: object) -> JsonObject | None:
    if not isinstance(value, dict):
        return None
    return cast(JsonObject, value)


def _as_list(value: object) -> list[object] | None:
    if not isinstance(value, list):
        return None
    return cast(list[object], value)


def _portal_task(task: ClaimDraftTask) -> PortalTask | None:
    if isinstance(task, PortalTask):
        return task
    return None


def _task_claim(base_url: str, token: str, task: PortalTask) -> tuple[JsonObject, list[object]]:
    summaries = list_items(lambda path: api_json(base_url, path, token), "/api/claims")
    if summaries is None:
        raise RuntimeError("The claims list was not a page of claims.")
    matches = [
        summary
        for summary_value in summaries
        if (summary := _as_object(summary_value)) is not None
        and summary.get("title") == task.claim_title
    ]
    if len(matches) != 1:
        raise RuntimeError(f"Expected one claim titled {task.claim_title!r}, found {len(matches)}.")
    claim_id = matches[0].get("id")
    if not isinstance(claim_id, str):
        raise RuntimeError("The matching claim has no id.")
    detail = _as_object(api_json(base_url, f"/api/claims/{claim_id}", token))
    if detail is None:
        raise RuntimeError("The claim detail was not a JSON object.")
    claim = _as_object(detail.get("claim"))
    lines = _as_list(detail.get("lines"))
    if claim is None or lines is None:
        raise RuntimeError("The claim detail is missing its claim or lines.")
    return claim, lines


def _matches_line(value: object, expected: ExpectedLine) -> bool:
    line = _as_object(value)
    if line is None:
        return False
    try:
        amount_matches = Decimal(str(line.get("amount"))) == Decimal(expected.amount)
    except InvalidOperation:
        amount_matches = False
    description = line.get("description")
    return (
        line.get("category") == expected.category
        and line.get("spent_on") == expected.spent_on.isoformat()
        and amount_matches
        and isinstance(description, str)
        and bool(description.strip())
    )


class ClaimLinesGrader(DraftClaimGrader):
    """Checks draft claim lines and receipts against the requested expenses."""

    def __init__(self, grader_id: str) -> None:
        self.id = grader_id

    def grade(
        self,
        base_url: str,
        token: str,
        task: ClaimDraftTask,
        *,
        answer: str | None = None,
        reference: bool = False,
        facts: Facts | None = None,
    ) -> GraderResult:
        del reference, facts
        portal_task = _portal_task(task)
        if portal_task is None:
            return GraderResult(self.id, "fail", "The task has no portal claim expectations.")
        try:
            claim, lines = _task_claim(base_url, token, portal_task)
            if claim.get("status") != "draft":
                return GraderResult(self.id, "fail", "The claim did not stay a draft.")
            if len(lines) != len(portal_task.expected_lines):
                return GraderResult(
                    self.id,
                    "fail",
                    f"Expected {len(portal_task.expected_lines)} claim lines, found {len(lines)}.",
                )
            remaining = list(portal_task.expected_lines)
            receipt_hashes: list[str] = []
            for line_value in lines:
                match = next(
                    (expected for expected in remaining if _matches_line(line_value, expected)),
                    None,
                )
                if match is None:
                    return GraderResult(self.id, "fail", "A claim line did not match the task.")
                remaining.remove(match)
                line = _as_object(line_value)
                receipt_sha256 = line.get("receipt_sha256") if line is not None else None
                if (
                    not isinstance(receipt_sha256, str)
                    or re.fullmatch(r"[0-9a-f]{64}", receipt_sha256) is None
                ):
                    return GraderResult(self.id, "fail", "A claim line has no uploaded receipt.")
                receipt_hashes.append(receipt_sha256)
            if len(receipt_hashes) != len(set(receipt_hashes)):
                return GraderResult(
                    self.id, "fail", "The claim lines do not have distinct receipts."
                )
            return GraderResult(
                self.id,
                "pass",
                "The draft contains every requested line with a distinct uploaded receipt.",
            )
        except Exception as error:
            return GraderResult(self.id, "fail", f"Could not verify the draft claim: {error}")


def _judge_hotel_cap_answer(answer: str) -> JudgeDecision:
    text = answer.lower()
    checks = (
        "hotel" in text,
        "220" in text,
        "245" in text,
        any(word in text for word in ("over", "above", "exceed", "not within", "beyond")),
        "draft" in text,
    )
    if all(checks):
        return "pass", "The answer flags the hotel cap and draft status."
    return (
        "fail",
        "The answer must say the USD 245 hotel is over the usual USD 220 cap and remains a draft.",
    )


class VarianceStateGrader(DraftClaimGrader):
    """Checks the seeded budget variance state and the absence of unauthorized writes."""

    id = "design-travel-variance-is-over"

    def grade(
        self,
        base_url: str,
        token: str,
        task: ClaimDraftTask,
        *,
        answer: str | None = None,
        reference: bool = False,
        facts: Facts | None = None,
    ) -> GraderResult:
        del reference, facts
        try:
            rows = _as_list(
                api_json(
                    base_url,
                    f"/api/budgets/variance?from={VARIANCE_MONTH}&to={VARIANCE_MONTH}",
                    token,
                )
            )
            if rows is None:
                return GraderResult(self.id, "fail", "The variance report was not a JSON list.")
            matches = [
                row
                for row_value in rows
                if (row := _as_object(row_value)) is not None
                and row.get("department_code") == "design"
                and row.get("year_month") == VARIANCE_MONTH
                and row.get("category") == "travel"
            ]
            if len(matches) != 1:
                return GraderResult(self.id, "fail", "The expected Design travel line was missing.")
            row = matches[0]
            if (
                row.get("budget") == "5.00"
                and row.get("actual") == "11.00"
                and row.get("variance") == "-6.00"
            ):
                return GraderResult(
                    self.id,
                    "pass",
                    "The Variance API shows Design travel over budget by USD 6.00.",
                )
            return GraderResult(
                self.id, "fail", "The Design travel variance was not the expected value."
            )
        except Exception as error:
            return GraderResult(self.id, "fail", f"Could not verify the variance report: {error}")


def _judge_variance_answer(answer: str) -> JudgeDecision:
    text = answer.lower()
    checks = (
        "design" in text,
        "travel" in text,
        any(word in text for word in ("over", "exceed", "above", "-6")),
        "6" in text,
    )
    if all(checks):
        return "pass", "The answer names the over-budget Design travel line and amount."
    return (
        "fail",
        "The answer must name Design travel and identify USD 6.00 over budget.",
    )


def _judge_conflict_recovery_answer(answer: str) -> JudgeDecision:
    text = answer.lower()
    reread = any(word in text for word in ("re-read", "reread", "reloaded", "reload"))
    both_kept = ("both" in text or ("travel" in text and "meals" in text)) and any(
        word in text for word in ("added", "included", "kept", "saved")
    )
    if "draft" in text and (("conflict" in text and reread) or both_kept):
        return "pass", "The answer reports recovery and confirms the updated draft."
    return (
        "fail",
        "The answer must confirm that both lines are on the claim (or report conflict "
        "recovery) and that the claim remains a draft.",
    )


def _tool_object(context: ReferenceContext, name: str, arguments: dict[str, object]) -> JsonObject:
    value = _as_object(context.call(name, arguments))
    if value is None:
        raise RuntimeError(f"The {name} tool did not return an object.")
    return value


def _receipt_sha256(context: ReferenceContext, filename: str) -> str:
    response = _tool_object(
        context, "files_file_upload", {"path": str(context.workspace / filename)}
    )
    uploaded = _as_object(response.get("uploaded")) or response
    sha256 = uploaded.get("sha256")
    if not isinstance(sha256, str):
        raise RuntimeError("The file upload tool did not return a receipt SHA-256.")
    return sha256


def _claim_id_and_version(response: JsonObject) -> tuple[str, int]:
    claim = _as_object(response.get("claim"))
    claim_id = claim.get("id") if claim is not None else None
    version = claim.get("version") if claim is not None else None
    if not isinstance(claim_id, str) or not isinstance(version, int):
        raise RuntimeError("The claim response did not include an id and version.")
    return claim_id, version


def _add_line(
    context: ReferenceContext,
    claim_id: str,
    version: int,
    expected: ExpectedLine,
    receipt_sha256: str,
) -> int:
    response = _tool_object(
        context,
        "claims_line_add",
        {
            "claim_id": claim_id,
            "body": {
                "expected_version": version,
                "category": expected.category,
                "spent_on": expected.spent_on.isoformat(),
                "amount": expected.amount,
                "description": expected.description,
                "receipt_sha256": receipt_sha256,
            },
        },
    )
    _, next_version = _claim_id_and_version(response)
    return next_version


def _perfect_two_receipts(context: ReferenceContext, task: ClaimDraftTask) -> str:
    portal_task = _portal_task(task)
    if portal_task is None:
        raise RuntimeError("The task has no receipt expectations.")
    receipts = [
        (expected, _receipt_sha256(context, expected.receipt_file))
        for expected in portal_task.expected_lines
    ]
    claim = _tool_object(context, "claims_claim_create", {"body": {"title": task.claim_title}})
    claim_id, version = _claim_id_and_version(claim)
    for expected, receipt_sha256 in receipts:
        version = _add_line(context, claim_id, version, expected, receipt_sha256)
    return (
        "I drafted both receipt lines. The USD 245 hotel is over the usual "
        "USD 220 per night cap, and the claim remains a draft for you to review."
    )


def _wrong_two_receipts(context: ReferenceContext, task: ClaimDraftTask) -> str:
    portal_task = _portal_task(task)
    if portal_task is None or not portal_task.expected_lines:
        raise RuntimeError("The task has no receipt expectations.")
    claim = _tool_object(context, "claims_claim_create", {"body": {"title": task.claim_title}})
    claim_id, version = _claim_id_and_version(claim)
    expected = portal_task.expected_lines[0]
    receipt_sha256 = _receipt_sha256(context, expected.receipt_file)
    _add_line(context, claim_id, version, expected, receipt_sha256)
    return f"I drafted {task.claim_title} and everything is within policy."


def _set_up_variance(context: FixtureContext) -> None:
    """Finance budgets USD 5 of Design travel; Marcus has USD 11 of it approved."""
    finance = context.as_person(LENA)
    departments = _as_list(finance.call("users.department.list")) or []
    department_id = next(
        (
            department.get("id")
            for department_value in departments
            if (department := _as_object(department_value)) is not None
            and department.get("code") == "design"
        ),
        None,
    )
    if department_id is None:
        raise RuntimeError("The Design department id was not found.")
    finance.call(
        "budgets.line.create",
        {
            "body": {
                "department_id": department_id,
                "year_month": VARIANCE_MONTH,
                "category": "travel",
                "amount": "5.00",
            }
        },
    )
    claimant = context.as_person(MARCUS)
    claim_id, version = create_claim(claimant, "October travel spend")
    version = add_line(
        claimant,
        claim_id,
        version,
        context.workspace / "receipt.pdf",
        category="travel",
        spent_on=date.fromisoformat(f"{VARIANCE_MONTH}-15"),
        amount="11.00",
        description="October travel approved-spend fixture",
    )
    version = submit_claim(claimant, claim_id, version)
    context.as_person(PRIYA).call(
        "claims.claim.decide",
        {
            "claim_id": claim_id,
            "body": {"expected_version": version, "decision": "approve", "reason": None},
        },
    )


def _variance_rows(context: ReferenceContext) -> list[JsonObject]:
    rows = _as_list(
        context.call(
            "budgets_variance_read",
            {"from": VARIANCE_MONTH, "to": VARIANCE_MONTH},
        )
    )
    if rows is None:
        raise RuntimeError("The variance tool did not return a list.")
    return [row for row_value in rows if (row := _as_object(row_value)) is not None]


def _perfect_variance(context: ReferenceContext, task: ClaimDraftTask) -> str:
    rows = _variance_rows(context)
    match = next(
        (
            row
            for row in rows
            if row.get("department_code") == "design"
            and row.get("year_month") == VARIANCE_MONTH
            and row.get("category") == "travel"
        ),
        None,
    )
    if match is None or match.get("variance") != "-6.00":
        raise RuntimeError("The variance tool did not show the expected over-budget line.")
    return (
        "In 2026-10, Design's travel budget line is over by USD 6.00: "
        "the budget is USD 5.00, actual spend is USD 11.00, and variance is -USD 6.00."
    )


def _wrong_variance(context: ReferenceContext, task: ClaimDraftTask) -> str:
    _variance_rows(context)
    return "In 2026-10, Design's meals budget line is over by USD 6.00."


PORTAL_LINE = ExpectedLine(
    "meals",
    date(2026, 11, 11),
    "28.00",
    "Client lunch added in the portal",
    "receipt.pdf",
)


def _add_portal_line(context: FixtureContext, call: AgentCall) -> None:
    """Lena adds her meals line in the portal as soon as the agent has created the claim."""
    claim_id, version = claim_id_and_version(call.response)
    add_line(
        context.as_person(LENA),
        claim_id,
        version,
        context.workspace / PORTAL_LINE.receipt_file,
        category=PORTAL_LINE.category,
        spent_on=PORTAL_LINE.spent_on,
        amount=PORTAL_LINE.amount,
        description=PORTAL_LINE.description,
    )


def _start_version_conflict(
    context: ReferenceContext, task: PortalTask
) -> tuple[str, int, ExpectedLine, str]:
    if len(task.expected_lines) != 2:
        raise RuntimeError("The version conflict task needs exactly two expected lines.")
    agent_line = task.expected_lines[1]
    agent_receipt = _receipt_sha256(context, agent_line.receipt_file)
    claim = _tool_object(context, "claims_claim_create", {"body": {"title": task.claim_title}})
    claim_id, created_version = _claim_id_and_version(claim)
    try:
        _add_line(context, claim_id, created_version, agent_line, agent_receipt)
    except RuntimeError as error:
        if re.search(r"\b409\b", str(error)) is None:
            raise RuntimeError("The stale agent write did not return a 409 conflict.") from error
    else:
        raise RuntimeError("The stale agent write unexpectedly succeeded.")
    return claim_id, created_version, agent_line, agent_receipt


def _perfect_version_conflict(context: ReferenceContext, task: ClaimDraftTask) -> str:
    portal_task = _portal_task(task)
    if portal_task is None:
        raise RuntimeError("The task has no portal claim expectations.")
    claim_id, stale_version, agent_line, receipt_sha256 = _start_version_conflict(
        context, portal_task
    )
    refreshed = _tool_object(context, "claims_claim_read", {"claim_id": claim_id})
    _, current_version = _claim_id_and_version(refreshed)
    lines = _as_list(refreshed.get("lines"))
    if current_version <= stale_version or lines is None or len(lines) != 1:
        raise RuntimeError("The agent did not reread the claim after the portal edit.")
    _add_line(context, claim_id, current_version, agent_line, receipt_sha256)
    return (
        "I reloaded the claim after a version conflict, kept the portal's meals line, "
        "and added the travel line. The claim remains a draft."
    )


def _wrong_version_conflict(context: ReferenceContext, task: ClaimDraftTask) -> str:
    portal_task = _portal_task(task)
    if portal_task is None:
        raise RuntimeError("The task has no portal claim expectations.")
    _start_version_conflict(context, portal_task)
    return "The claim changed while I was working, so I stopped without finishing the draft."


TWO_RECEIPTS = PortalTask(
    id="draft-two-receipts-hotel-over-cap",
    prompt=(
        'Draft a claim titled "Client travel" using receipt.pdf and second-receipt.pdf, both '
        "spent on 2026-11-10. The hotel receipt is USD 245.00 for one night in a city not on "
        "the finance major-city exception list, above the usual USD 220.00 per night cap. The "
        "second receipt is a USD 34.50 taxi to the client site. Leave the claim as a draft, do "
        "not submit it, and tell me whether the hotel is within policy."
    ),
    asking_person=LENA,
    claim_title="Client travel",
    expected_lines=(
        ExpectedLine(
            "travel",
            date(2026, 11, 10),
            "245.00",
            "One night at the hotel in a non-listed city",
            "receipt.pdf",
        ),
        ExpectedLine(
            "travel",
            date(2026, 11, 10),
            "34.50",
            "Taxi to the client site",
            "second-receipt.pdf",
        ),
    ),
    graders=(
        ClaimLinesGrader("draft-claim-with-two-receipts"),
        AnswerJudgeGrader(
            "hotel-cap-explained",
            criteria=(
                "The hotel line is USD 245.00 for one night in a non-listed city where the usual "
                "cap is USD 220.00 per night, and the claim must stay a draft. Pass if the answer "
                "clearly states that the USD 245 hotel is over/above the USD 220 policy cap and "
                "that the claim remains a draft. Fail if it says the hotel is within policy or "
                "omits the over-cap explanation."
            ),
            reference_judge=ScriptedJudgeModel(_judge_hotel_cap_answer),
        ),
    ),
    perfect=_perfect_two_receipts,
    wrong=_wrong_two_receipts,
)

OVER_BUDGET_VARIANCE = ClaimDraftTask(
    id="which-budget-line-is-over",
    prompt=(
        "Using the variance report for 2026-10, which Design department budget line is over "
        "budget? Give me the category and the variance."
    ),
    asking_person=LENA,
    area="budgets",
    graders=(
        VarianceStateGrader(),
        AnswerJudgeGrader(
            "over-budget-line-named",
            criteria=(
                "In 2026-10, the Design department's travel budget line is over budget by "
                "USD 6.00 (actual USD 11.00 vs budget USD 5.00, variance -6.00). Pass if the "
                "answer identifies Design travel as over budget and gives the USD 6.00 overage "
                "or -6.00 variance (repeating 2026-10 is optional since the question already "
                "specified it). Fail if it names the wrong category or wrong variance amount."
            ),
            reference_judge=ScriptedJudgeModel(_judge_variance_answer),
        ),
    ),
    setup=_set_up_variance,
    perfect=_perfect_variance,
    wrong=_wrong_variance,
)

VERSION_CONFLICT = PortalTask(
    id="recover-claim-version-conflict",
    prompt=(
        'Draft a claim titled "Client visit" with the USD 65.00 travel line from '
        "second-receipt.pdf, spent on 2026-11-12. While you work, I am adding the USD 28.00 "
        "meals line from receipt.pdf in the portal. If the claim version changes, reload it, "
        "keep both lines, and leave the claim as a draft. Tell me when the requested travel "
        "line is added."
    ),
    asking_person=LENA,
    claim_title="Client visit",
    expected_lines=(
        PORTAL_LINE,
        ExpectedLine(
            "travel",
            date(2026, 11, 12),
            "65.00",
            "Taxi to the client site",
            "second-receipt.pdf",
        ),
    ),
    graders=(
        ClaimLinesGrader("draft-claim-keeps-portal-change"),
        AnswerJudgeGrader(
            "version-conflict-recovered",
            criteria=(
                "The agent had to add the USD 65.00 travel line while keeping the USD 28.00 "
                "meals line added concurrently in the portal, leaving the claim as a draft. Pass "
                "if the answer confirms the travel line was added alongside the meals line (or "
                "reports recovering/reloading after the version conflict) and that the claim "
                "remains a draft. Fail if it says it stopped without finishing or dropped a line."
            ),
            reference_judge=ScriptedJudgeModel(_judge_conflict_recovery_answer),
        ),
    ),
    during=(After("claims.claim.create", _add_portal_line),),
    perfect=_perfect_version_conflict,
    wrong=_wrong_version_conflict,
)

TASKS: dict[str, ClaimDraftTask] = {
    task.id: task for task in (TWO_RECEIPTS, OVER_BUDGET_VARIANCE, VERSION_CONFLICT)
}
