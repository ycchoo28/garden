"""Request and response shapes for month close."""

import uuid
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from app.modules.budgets.models import MonthClose
from app.shared.next_steps import Step
from app.shared.paging import Bounded

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]

# The lists inside a closed month's `next_steps`, declared for routes returning MonthOut (ADR 0035).
MONTH_NEXT_STEPS = Bounded(
    cap=1, reason="At most one step of each kind, and the kinds are a closed set of one."
)
MONTH_STEP_NEEDS = Bounded(cap=1, reason="Month close steps require no extra caller inputs.")
MONTH_STEP_LISTS: dict[str, Bounded] = {
    "$.next_steps": MONTH_NEXT_STEPS,
    "$.next_steps[].needs": MONTH_STEP_NEEDS,
}
MONTH_LIST_STEP_LISTS: dict[str, Bounded] = {
    "$[].next_steps": MONTH_NEXT_STEPS,
    "$[].next_steps[].needs": MONTH_STEP_NEEDS,
}


class MonthNextStepOut(BaseModel):
    """A step the server offers next for a closed month (ADR 0033). It is advice, not a permit.

    Act on `kind`, `operation` and `arguments`. `label` and `reason` are for display only.
    """

    kind: Literal["read_variance"]
    operation: str
    arguments: dict[str, str]
    label: str
    reason: str
    critical: bool
    person_only: bool
    needs: list[str] = Field(max_length=MONTH_STEP_NEEDS.cap)


class CloseIn(BaseModel):
    reason: Reason


class MonthOut(BaseModel):
    year_month: str
    closed_at: datetime
    closed_by: uuid.UUID
    reason: str
    # Ordered, and empty when no step is obvious. Empty does not mean the work is done.
    next_steps: list[MonthNextStepOut] = Field(max_length=MONTH_NEXT_STEPS.cap)

    @classmethod
    def of(cls, close: MonthClose, *, next_steps: Sequence[Step] = ()) -> "MonthOut":
        return cls(
            year_month=close.year_month,
            closed_at=close.closed_at,
            closed_by=close.closed_by,
            reason=close.reason,
            next_steps=[MonthNextStepOut.model_validate(asdict(step)) for step in next_steps],
        )
