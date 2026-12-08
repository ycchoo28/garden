"""The audit trail: a saved change records who made it, in the same transaction as the change."""

from datetime import UTC, datetime, timedelta
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI, Request
from httpx import AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.core.audit.models import AuditEvent
from app.core.users import CurrentPerson, current_person
from app.core.users.access import SESSION_COOKIE
from app.core.users.service import UserService, get_user_service
from app.shared.db import session_factory
from app.shared.ids import new_id
from app.shared.request_login import VIA_AGENT, RequestLogin, current_request_login
from tests.fakes import FakeIdentity
from tests.paging import assert_pages_through
from tests.support import sign_in

PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
LOGIN_CREATED = datetime(2026, 11, 3, 8, 30, tzinfo=UTC)


@pytest.mark.asyncio
async def test_upload_writes_an_audit_row_with_the_actor(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, "marcus.lee@fernhill.example")
    upload = await client.post("/api/files", files={"file": ("brief.png", PNG_HEADER, "image/png")})
    assert upload.status_code == 200, upload.text
    await sign_in(client, identity, "lena.fischer@fernhill.example")
    events = (await client.get("/api/audit/events")).json()["items"]
    upload_events = [event for event in events if event["operation"] == "files.file.upload"]
    assert len(upload_events) == 1
    assert upload_events[0]["acting_as_agent"] is False
    assert upload_events[0]["summary"].startswith("Uploaded brief.png")


@pytest.mark.asyncio
async def test_agent_login_marks_the_row_as_acting_as_agent(
    app: FastAPI, client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, "marcus.lee@fernhill.example")

    async def as_agent(
        request: Request,
        service: Annotated[UserService, Depends(get_user_service)],
    ) -> CurrentPerson:
        # Stand in for a CLI login: the same person, but the request is marked as an agent's.
        person = await service.current_person(
            request.cookies.get(SESSION_COOKIE), request.app.state.roles
        )
        _ = current_request_login.set(
            RequestLogin(via=VIA_AGENT, device="laptop", created_at=LOGIN_CREATED)
        )
        return person

    app.dependency_overrides[current_person] = as_agent
    try:
        upload = await client.post(
            "/api/files", files={"file": ("agent.png", PNG_HEADER, "image/png")}
        )
    finally:
        del app.dependency_overrides[current_person]
    assert upload.status_code == 200, upload.text
    await sign_in(client, identity, "lena.fischer@fernhill.example")
    events = (await client.get("/api/audit/events")).json()["items"]
    agent_rows = [event for event in events if event["summary"].startswith("Uploaded agent.png")]
    assert len(agent_rows) == 1
    assert agent_rows[0]["acting_as_agent"] is True
    # The API does not show the device; the row holds it for the trail, so read it from the table.
    async with session_factory(get_settings().database_url)() as session:
        [row] = (
            await session.scalars(
                select(AuditEvent).where(AuditEvent.summary.startswith("Uploaded agent.png"))
            )
        ).all()
    assert row.device == "laptop"
    assert row.login_created_at == LOGIN_CREATED


@pytest.mark.asyncio
async def test_audit_log_is_refused_to_employees(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, "marcus.lee@fernhill.example")
    assert (await client.get("/api/audit/events")).status_code == 403


@pytest.mark.asyncio
async def test_the_event_list_pages_through_every_row_in_range(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    start = datetime(2025, 3, 1, tzinfo=UTC)
    end = start + timedelta(days=1)
    # Three share each instant, so only the id orders them. Two fall outside the range.
    moments = [start + timedelta(hours=number // 3) for number in range(8)]
    inside = [_event(moment) for moment in moments]
    outside = [_event(start - timedelta(seconds=1)), _event(end)]
    async with session_factory(get_settings().database_url)() as session:
        session.add_all([*inside, *outside])
        await session.commit()
        newest = sorted(inside, key=lambda row: (row.occurred_at, row.id), reverse=True)
        expected = [str(row.id) for row in newest]
    await sign_in(client, identity, "lena.fischer@fernhill.example")
    await assert_pages_through(
        client,
        "/api/audit/events",
        expected,
        params={"occurred_from": start.isoformat(), "occurred_to": end.isoformat()},
        other_params={"occurred_from": start.isoformat()},
        limit=2,
    )


def _event(occurred_at: datetime) -> AuditEvent:
    return AuditEvent(
        id=new_id(),
        occurred_at=occurred_at,
        actor_id=new_id(),
        acting_as_agent=False,
        operation="demo.row.save",
        target="demo",
        summary="Saved a demo row",
    )
