"""The confirmation gate, exercised through a test-only route that marks an action as critical."""

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Annotated

import pytest
import pytest_asyncio
from fastapi import APIRouter, Depends
from httpx import ASGITransport, AsyncClient

from app.core.agent import CONFIRMATION_HEADER, ConfirmAction, confirm_agent_action
from app.core.users import CurrentPerson, current_person, require
from app.core.users.scope import DataScope
from app.main import create_app
from app.shared.clock import get_clock
from app.shared.operations import op
from app.shared.request_login import VIA_AGENT, RequestLogin, current_request_login
from tests.fakes import MovableClock

PERSON_ID = uuid.UUID("0190f0a0-0000-7000-8000-000000000001")
DECIDER = CurrentPerson(
    id=PERSON_ID,
    name="Test Person",
    email="test@example.test",
    department_id=PERSON_ID,
    department_code="design",
    department_name="Design",
    roles=frozenset({"employee"}),
    permissions=frozenset({"users.self", "agent.confirmations.decide"}),
    scope=DataScope(all_departments=False, department_ids=frozenset()),
)


async def _as_agent() -> None:
    _ = current_request_login.set(RequestLogin(via=VIA_AGENT, device="laptop"))


gated = APIRouter()


@gated.post(
    "/test/gated",
    dependencies=[Depends(_as_agent)],
    **op("platform.gate.run", "Test-only critical action.", confirm=True),
)
async def gated_action(
    body: dict[str, str],
    person: Annotated[CurrentPerson, require("users.self")],
    confirm: Annotated[ConfirmAction, confirm_agent_action("platform.gate.run")],
) -> dict[str, str]:
    await confirm()
    return {"ran": body["name"], "for": str(person.id)}


@gated.post(
    "/test/gated-browser",
    **op("platform.gate.browse", "Test-only critical action for browsers.", confirm=True),
)
async def gated_browser(
    body: dict[str, str],
    confirm: Annotated[ConfirmAction, confirm_agent_action("platform.gate.run")],
) -> dict[str, str]:
    await confirm()
    return {"ran": body["name"]}


@pytest_asyncio.fixture
async def gate(clean_database: None, clock: MovableClock) -> AsyncIterator[AsyncClient]:
    app = create_app()
    app.include_router(gated)
    app.dependency_overrides[current_person] = lambda: DECIDER
    app.dependency_overrides[get_clock] = lambda: clock
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
        yield http


async def _challenge(gate: AsyncClient, body: dict[str, str]) -> dict[str, str]:
    response = await gate.post("/test/gated", json=body)
    assert response.status_code == 428, response.text
    return response.json()


async def _approve(gate: AsyncClient, confirmation_id: str) -> dict[str, object]:
    decided = await gate.post(
        f"/api/agent/my-confirmations/{confirmation_id}/decision", json={"decision": "approve"}
    )
    assert decided.status_code == 200, decided.text
    payload: dict[str, object] = decided.json()
    assert payload["status"] == "used"
    return payload


@pytest.mark.asyncio
async def test_agent_action_without_approval_answers_428_with_the_way_to_approve(
    gate: AsyncClient,
) -> None:
    problem = await _challenge(gate, {"name": "first"})
    assert problem["status"] == 428
    assert problem["confirmation_id"]
    assert problem["confirmation_url"].endswith(
        f"/agent/confirmations/{problem['confirmation_id']}"
    )


@pytest.mark.asyncio
async def test_approval_runs_the_stored_request_once_and_records_the_result(
    gate: AsyncClient,
) -> None:
    problem = await _challenge(gate, {"name": "first"})
    decided = await _approve(gate, problem["confirmation_id"])
    assert decided["result"] == {
        "success": True,
        "http_status": 200,
        "body": {"ran": "first", "for": str(PERSON_ID)},
    }
    read = await gate.get(f"/api/agent/my-confirmations/{problem['confirmation_id']}")
    assert read.status_code == 200
    assert read.json()["status"] == "used"
    assert read.json()["result"] == decided["result"]
    again = await gate.post(
        f"/api/agent/my-confirmations/{problem['confirmation_id']}/decision",
        json={"decision": "approve"},
    )
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_retrying_with_header_cannot_tamper_with_an_approval(gate: AsyncClient) -> None:
    problem = await _challenge(gate, {"name": "first"})
    changed = await gate.post(
        "/test/gated",
        json={"name": "second"},
        headers={CONFIRMATION_HEADER: problem["confirmation_id"]},
    )
    assert changed.status_code == 428
    assert changed.json()["confirmation_id"] != problem["confirmation_id"]
    # Approving the original confirmation runs the original stored request ("first").
    decided = await _approve(gate, problem["confirmation_id"])
    assert decided["result"] == {
        "success": True,
        "http_status": 200,
        "body": {"ran": "first", "for": str(PERSON_ID)},
    }


@pytest.mark.asyncio
async def test_rejected_confirmation_never_runs(gate: AsyncClient) -> None:
    problem = await _challenge(gate, {"name": "first"})
    rejected = await gate.post(
        f"/api/agent/my-confirmations/{problem['confirmation_id']}/decision",
        json={"decision": "reject"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    assert rejected.json()["result"] is None
    again = await gate.post(
        f"/api/agent/my-confirmations/{problem['confirmation_id']}/decision",
        json={"decision": "approve"},
    )
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_confirmation_expires_after_ten_minutes(
    gate: AsyncClient, clock: MovableClock
) -> None:
    problem = await _challenge(gate, {"name": "first"})
    clock.advance(timedelta(minutes=11))
    decided = await gate.post(
        f"/api/agent/my-confirmations/{problem['confirmation_id']}/decision",
        json={"decision": "approve"},
    )
    assert decided.status_code == 409
    read = await gate.get(f"/api/agent/my-confirmations/{problem['confirmation_id']}")
    assert read.status_code == 200
    assert read.json()["status"] == "expired"
    assert read.json()["result"] is None


@pytest.mark.asyncio
async def test_browser_requests_pass_the_gate_without_confirmation(gate: AsyncClient) -> None:
    response = await gate.post("/test/gated-browser", json={"name": "web"})
    assert response.status_code == 200
    assert response.json()["ran"] == "web"


@pytest.mark.asyncio
async def test_owner_reads_a_pending_confirmation(gate: AsyncClient) -> None:
    problem = await _challenge(gate, {"name": "first"})
    other = await gate.get(f"/api/agent/my-confirmations/{problem['confirmation_id']}")
    assert other.status_code == 200
    assert other.json()["status"] == "pending"
    unknown = await gate.get("/api/agent/my-confirmations/0190f0a0-0000-7000-8000-0000000000ff")
    assert unknown.status_code == 404
