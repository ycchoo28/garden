"""Next steps of the month-close chain (ADR 0033): after closing and listing closed months."""

from dataclasses import dataclass, field
from typing import Any, get_args

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.modules.budgets.months.schemas import MonthNextStepOut
from app.modules.budgets.months.steps import RULES, month_step_rules
from app.shared.next_steps import offer
from tests.fakes import FakeIdentity
from tests.support import bearer, cli_sign_in, sign_in

LENA = "lena.fischer@fernhill.example"  # finance
MONTH = "2034-04"


@pytest.mark.asyncio
async def test_closing_and_listing_months_offers_variance_report(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, LENA)
    closed = await client.post(f"/api/budgets/months/{MONTH}/close", json={"reason": "Books final"})
    assert closed.status_code == 201, closed.text
    expected: list[dict[str, Any]] = [
        {
            "kind": "read_variance",
            "operation": "budgets.variance.read",
            "arguments": {"from": MONTH, "to": MONTH},
            "label": "Check the variance report",
            "reason": "The month is closed. Review budget against approved spend for that month.",
            "critical": False,
            "person_only": False,
            "needs": [],
        }
    ]
    assert closed.json()["next_steps"] == expected

    listed = await client.get("/api/budgets/months")
    assert listed.status_code == 200, listed.text
    row = next(item for item in listed.json() if item["year_month"] == MONTH)
    assert row["next_steps"] == expected


@pytest.mark.asyncio
async def test_agent_login_sees_read_variance_as_agent_allowed(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, LENA)
    month = "2034-05"
    closed = await client.post(f"/api/budgets/months/{month}/close", json={"reason": "Done"})
    assert closed.status_code == 201, closed.text

    token = await cli_sign_in(client, identity, LENA)
    listed = await client.get("/api/budgets/months", headers=bearer(token))
    assert listed.status_code == 200, listed.text
    row = next(item for item in listed.json() if item["year_month"] == month)
    assert len(row["next_steps"]) == 1
    assert row["next_steps"][0]["kind"] == "read_variance"
    assert row["next_steps"][0]["person_only"] is False


@dataclass(frozen=True)
class StubCaller:
    permissions: frozenset[str] = field(default_factory=frozenset[str])
    person_only: frozenset[str] = field(default_factory=frozenset[str])


def test_month_step_rules_match_schema_and_contract(app: FastAPI) -> None:
    schema_kinds = set(get_args(MonthNextStepOut.model_fields["kind"].annotation))
    assert {rule.kind for rule in RULES} == schema_kinds

    operations: dict[str, dict[str, Any]] = {}
    for path_item in app.openapi()["paths"].values():
        for operation in path_item.values():
            if isinstance(operation, dict) and "operationId" in operation:
                operations[operation["operationId"]] = operation

    for rule in RULES:
        assert rule.operation in operations, f"unknown operation {rule.operation}"
        assert rule.critical is bool(operations[rule.operation]["x-agent"]["confirm"])

    # Permission filter drops steps the caller lacks.
    assert offer(month_step_rules(), StubCaller(), {"from": MONTH, "to": MONTH}) == []
