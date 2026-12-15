"""The variance service on its own: range checks, the caller's department scope and the sums."""

import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import cast

import pytest

from app.core.users import CurrentPerson
from app.core.users.scope import DataScope
from app.modules.budgets.variance.repository import VarianceRepository
from app.modules.budgets.variance.service import VarianceService
from app.modules.budgets.variance.views import VarianceRow
from app.shared.errors import Unprocessable

DESIGN = uuid.uuid4()


class RowsFake:
    """Answers with fixed rows and remembers what the service asked for."""

    def __init__(self, rows: Sequence[VarianceRow]) -> None:
        self.result = list(rows)
        self.asked: list[dict[str, object]] = []

    async def rows(
        self,
        *,
        first_month: str,
        last_month: str,
        department_ids: frozenset[uuid.UUID] | None,
    ) -> Sequence[VarianceRow]:
        self.asked.append({"first": first_month, "last": last_month, "departments": department_ids})
        return self.result


def person(scope: DataScope) -> CurrentPerson:
    return CurrentPerson(
        id=uuid.uuid4(),
        name="Reader",
        email="reader@example.test",
        department_id=DESIGN,
        department_code="design",
        department_name="Design",
        roles=frozenset(),
        permissions=frozenset(),
        scope=scope,
    )


FINANCE = person(DataScope(all_departments=True, department_ids=frozenset()))
MANAGER = person(DataScope(all_departments=False, department_ids=frozenset({DESIGN})))


def row(budget: str | None, actual: str) -> VarianceRow:
    return VarianceRow(
        department_id=DESIGN,
        department_code="design",
        department_name="Design",
        year_month="2026-10",
        category="meals",
        budget=None if budget is None else Decimal(budget),
        actual=Decimal(actual),
    )


def service(fake: RowsFake) -> VarianceService:
    return VarianceService(cast(VarianceRepository, fake))


@pytest.mark.asyncio
async def test_variance_is_budget_minus_actual_and_none_without_a_budget() -> None:
    fake = RowsFake([row("1000.00", "80.00"), row("50.00", "75.50"), row(None, "12.00")])
    views = await service(fake).variance(FINANCE, first_month="2026-10", last_month="2026-10")
    assert [view.variance for view in views] == [Decimal("920.00"), Decimal("-25.50"), None]
    assert [view.actual for view in views] == [
        Decimal("80.00"),
        Decimal("75.50"),
        Decimal("12.00"),
    ]


@pytest.mark.asyncio
async def test_variance_asks_for_every_department_for_finance_and_only_its_own_for_a_manager() -> (
    None
):
    fake = RowsFake([])
    _ = await service(fake).variance(FINANCE, first_month="2026-01", last_month="2026-12")
    _ = await service(fake).variance(MANAGER, first_month="2026-01", last_month="2026-12")
    assert fake.asked == [
        {"first": "2026-01", "last": "2026-12", "departments": None},
        {"first": "2026-01", "last": "2026-12", "departments": frozenset({DESIGN})},
    ]


@pytest.mark.asyncio
async def test_a_single_month_range_is_allowed() -> None:
    fake = RowsFake([])
    assert await service(fake).variance(MANAGER, first_month="2026-10", last_month="2026-10") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "last", "fields"),
    [
        ("2026-13", "2026-12", ["from"]),
        ("2026-01", "26-12", ["to"]),
        ("bad", "worse", ["from", "to"]),
        ("2026-11", "2026-10", ["from"]),
    ],
)
async def test_a_bad_range_is_refused_before_the_query_runs(
    first: str, last: str, fields: list[str]
) -> None:
    fake = RowsFake([])
    with pytest.raises(Unprocessable) as refused:
        _ = await service(fake).variance(FINANCE, first_month=first, last_month=last)
    assert [error.field for error in refused.value.errors or []] == fields
    assert fake.asked == []
