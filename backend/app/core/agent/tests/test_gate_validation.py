"""Every critical route checks the request before it asks the person to approve it."""

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select

from app.config import get_settings
from app.core.agent.models import Confirmation
from app.core.audit.models import AuditEvent
from app.shared.db import session_factory
from tests.critical_calls import critical_calls, grant_every_role
from tests.fakes import FakeIdentity
from tests.support import bearer, cli_sign_in, sign_in

PERSON = "marcus.lee@fernhill.example"


async def _counts() -> tuple[int, int]:
    """How many confirmations and audit rows there are."""
    async with session_factory(get_settings().database_url)() as session:
        confirmations = await session.scalar(select(func.count()).select_from(Confirmation))
        events = await session.scalar(select(func.count()).select_from(AuditEvent))
    return confirmations or 0, events or 0


async def _agent(app: FastAPI, client: AsyncClient, identity: FakeIdentity) -> dict[str, str]:
    """The headers of a CLI login that holds every permission an agent may hold."""
    await grant_every_role(app, PERSON)
    token = await cli_sign_in(client, identity, PERSON)
    await sign_in(client, identity, PERSON)
    return bearer(token)


@pytest.mark.asyncio
async def test_an_invalid_request_answers_422_and_asks_for_no_approval(
    app: FastAPI, client: AsyncClient, identity: FakeIdentity
) -> None:
    agent = await _agent(app, client, identity)
    before = await _counts()
    for operation, (_, bad) in critical_calls(app, by_agent=True).items():
        for call in bad:
            response = await call.send(client, agent)
            assert response.status_code == 422, f"{operation}, {call.label}: {response.text}"
            assert await _counts() == before, f"{operation}, {call.label} left a record"


@pytest.mark.asyncio
async def test_a_valid_request_waits_for_approval_and_then_runs_once(
    app: FastAPI, client: AsyncClient, identity: FakeIdentity
) -> None:
    agent = await _agent(app, client, identity)
    for operation, (good, _) in critical_calls(app, by_agent=True).items():
        asked = await good.send(client, agent)
        assert asked.status_code == 428, f"{operation}: {asked.text}"
        confirmation_id = asked.json()["confirmation_id"]
        decided = await client.post(
            f"/api/agent/my-confirmations/{confirmation_id}/decision",
            json={"decision": "approve"},
        )
        assert decided.status_code == 200, f"{operation}: {decided.text}"
        payload = decided.json()
        assert payload["status"] == "used", f"{operation}: {payload}"
        # The handler ran in-process, here mostly 404 because the made-up record does not exist.
        assert payload["result"]["http_status"] in (200, 201, 204, 404), f"{operation}: {payload}"
        again = await client.post(
            f"/api/agent/my-confirmations/{confirmation_id}/decision",
            json={"decision": "approve"},
        )
        assert again.status_code == 409, f"{operation}: {again.text}"


@pytest.mark.asyncio
async def test_sign_in_and_permission_are_checked_before_the_request(
    app: FastAPI, client: AsyncClient, identity: FakeIdentity
) -> None:
    token = await cli_sign_in(client, identity, PERSON)
    before = await _counts()
    app.state.roles = ()
    for operation, (good, bad) in critical_calls(app).items():
        for call in (good, *bad):
            if call.refused_before_sign_in:
                continue
            anonymous = await call.send(client, {})
            assert anonymous.status_code == 401, f"{operation}, {call.label}: {anonymous.text}"
            refused = await call.send(client, bearer(token))
            assert refused.status_code == 403, f"{operation}, {call.label}: {refused.text}"
    assert await _counts() == before
