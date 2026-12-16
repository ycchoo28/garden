"""An agent's month close waits for the person's confirmation in the browser (ADRs 0019, 0037)."""

import pytest
from httpx import AsyncClient

from tests.fakes import FakeIdentity
from tests.support import bearer, cli_sign_in, sign_in

LENA = "lena.fischer@fernhill.example"  # finance
# A month far past the seeded year, so the test owns it.
MONTH = "2034-03"


async def _closed_months(client: AsyncClient) -> list[str]:
    listed = await client.get("/api/budgets/months")
    assert listed.status_code == 200, listed.text
    return [row["year_month"] for row in listed.json()]


@pytest.mark.asyncio
async def test_an_agent_close_waits_for_approval_then_closes_the_month_once(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    token = await cli_sign_in(client, identity, LENA)
    await sign_in(client, identity, LENA)
    body = {"reason": "Books sent"}

    challenged = await client.post(
        f"/api/budgets/months/{MONTH}/close", json=body, headers=bearer(token)
    )
    assert challenged.status_code == 428, challenged.text
    confirmation_id = challenged.json()["confirmation_id"]
    assert MONTH not in await _closed_months(client)

    decided = await client.post(
        f"/api/agent/my-confirmations/{confirmation_id}/decision", json={"decision": "approve"}
    )
    assert decided.status_code == 200, decided.text
    payload = decided.json()
    assert payload["status"] == "used"
    assert payload["result"]["success"] is True
    assert payload["result"]["http_status"] == 201
    assert payload["result"]["body"]["year_month"] == MONTH
    assert MONTH in await _closed_months(client)

    events = (await client.get("/api/audit/events")).json()["items"]
    [event] = [e for e in events if e["operation"] == "budgets.month.close"]
    assert event["target"] == f"month:{MONTH}"
    assert event["acting_as_agent"] is True
    assert event["confirmation_id"] == confirmation_id
    assert event["confirmed_at"] is not None

    replayed = await client.post(
        f"/api/agent/my-confirmations/{confirmation_id}/decision", json={"decision": "approve"}
    )
    assert replayed.status_code == 409, replayed.text


@pytest.mark.asyncio
async def test_an_agent_close_that_the_person_rejects_leaves_the_month_open(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    token = await cli_sign_in(client, identity, LENA)
    await sign_in(client, identity, LENA)
    body = {"reason": "Books sent"}

    challenged = await client.post(
        f"/api/budgets/months/{MONTH}/close", json=body, headers=bearer(token)
    )
    assert challenged.status_code == 428, challenged.text
    confirmation_id = challenged.json()["confirmation_id"]
    decided = await client.post(
        f"/api/agent/my-confirmations/{confirmation_id}/decision", json={"decision": "reject"}
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["status"] == "rejected"
    assert decided.json()["result"] is None

    again = await client.post(
        f"/api/agent/my-confirmations/{confirmation_id}/decision", json={"decision": "approve"}
    )
    assert again.status_code == 409, again.text
    assert MONTH not in await _closed_months(client)
    events = (await client.get("/api/audit/events")).json()["items"]
    assert not [e for e in events if e["operation"] == "budgets.month.close"]
