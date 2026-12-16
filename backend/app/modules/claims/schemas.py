"""Response shapes shared by the claims features. Money goes out as a two-decimal string."""

import uuid
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from app.core.approvals import DecisionView
from app.modules.claims.views import ClaimDetail, ClaimSummary, RunRecord
from app.shared.paging import Bounded


class VersionIn(BaseModel):
    expected_version: int = Field(ge=1)


class DecisionOut(BaseModel):
    outcome: str
    decided_by_name: str
    decided_at: datetime
    reason: str | None

    @classmethod
    def of(cls, view: DecisionView) -> "DecisionOut":
        return cls(
            outcome=view.outcome.value,
            decided_by_name=view.decided_by_name,
            decided_at=view.decided_at,
            reason=view.reason,
        )


class StepOut(BaseModel):
    position: int
    role: str
    decision: DecisionOut | None


class RunOut(BaseModel):
    id: uuid.UUID
    state: str
    started_at: datetime
    started_by_name: str
    cancelled_at: datetime | None
    cancel_reason: str | None
    steps: list[StepOut]

    @classmethod
    def of(cls, record: RunRecord) -> "RunOut":
        return cls(
            id=record.id,
            state=record.state.value,
            started_at=record.started_at,
            started_by_name=record.started_by_name,
            cancelled_at=record.cancelled_at,
            cancel_reason=record.cancel_reason,
            steps=[
                StepOut(
                    position=step.position,
                    role=step.role,
                    decision=None if step.decision is None else DecisionOut.of(step.decision),
                )
                for step in record.steps
            ],
        )


class ClaimSummaryOut(BaseModel):
    id: uuid.UUID
    title: str
    claimant_id: uuid.UUID
    claimant_name: str
    department_id: uuid.UUID
    department_code: str
    status: str
    total: Decimal
    version: int
    created_at: datetime

    @classmethod
    def of(cls, summary: ClaimSummary) -> "ClaimSummaryOut":
        return cls(
            id=summary.id,
            title=summary.title,
            claimant_id=summary.claimant_id,
            claimant_name=summary.claimant_name,
            department_id=summary.department_id,
            department_code=summary.department_code,
            status=summary.status.value,
            total=summary.total,
            version=summary.version,
            created_at=summary.created_at,
        )


class ClaimLineOut(BaseModel):
    id: uuid.UUID
    category: str
    spent_on: date
    amount: Decimal
    description: str
    receipt_sha256: str
    receipt_url: str


class ActionsOut(BaseModel):
    can_edit: bool
    can_submit: bool
    can_withdraw: bool
    can_decide: bool


# The lists inside a claim's `next_steps`, declared for every route that returns a claim (ADR 0035).
CLAIM_NEXT_STEPS = Bounded(
    cap=3, reason="At most one step of each kind, and the kinds are a closed set of three."
)
CLAIM_STEP_NEEDS = Bounded(cap=1, reason="The only input a claim step needs is a receipt file.")
CLAIM_STEP_LISTS: dict[str, Bounded] = {
    "$.next_steps": CLAIM_NEXT_STEPS,
    "$.next_steps[].needs": CLAIM_STEP_NEEDS,
}


class ClaimNextStepOut(BaseModel):
    """A step the server offers next for a claim (ADR 0033). It is advice, not a permit.

    Act on `kind`, `operation` and `arguments`. `label` and `reason` are for display only.
    """

    kind: Literal["add_line", "submit", "decide"]
    operation: str
    arguments: dict[str, str]
    label: str
    reason: str
    critical: bool
    person_only: bool
    needs: list[Literal["file"]] = Field(max_length=CLAIM_STEP_NEEDS.cap)


class ClaimDetailOut(BaseModel):
    claim: ClaimSummaryOut
    lines: list[ClaimLineOut]
    history: list[RunOut]
    actions: ActionsOut
    # Ordered, and empty when no step is obvious. Empty does not mean the work is done.
    next_steps: list[ClaimNextStepOut] = Field(max_length=CLAIM_NEXT_STEPS.cap)

    @classmethod
    def of(cls, detail: ClaimDetail) -> "ClaimDetailOut":
        return cls(
            claim=ClaimSummaryOut.of(detail.summary),
            lines=[
                ClaimLineOut(
                    id=line.id,
                    category=line.category,
                    spent_on=line.spent_on,
                    amount=line.amount,
                    description=line.description,
                    receipt_sha256=line.receipt_sha256,
                    receipt_url=f"/api/files/{line.receipt_sha256}",
                )
                for line in detail.lines
            ],
            history=[RunOut.of(record) for record in detail.history],
            actions=ActionsOut(
                can_edit=detail.can_edit,
                can_submit=detail.can_submit,
                can_withdraw=detail.can_withdraw,
                can_decide=detail.can_decide,
            ),
            next_steps=[
                ClaimNextStepOut.model_validate(asdict(step)) for step in detail.next_steps
            ],
        )
