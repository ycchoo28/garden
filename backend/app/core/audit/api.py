"""HTTP routes of the audit module."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime

from app.core.audit.schemas import AuditEventOut
from app.core.audit.service import AuditEntry, AuditService, get_audit_service
from app.core.users import CurrentPerson, require
from app.shared.operations import op
from app.shared.paging import Cursor, Page, Paged

router = APIRouter()

_LIST = "audit.event.list"
EVENTS = Paged(
    table="audit.event",
    growth="time",
    sort=("occurred_at desc", "id desc"),
    index="ix_event_occurred_at_id",
    mode=Cursor(reason="New events arrive at the top."),
)


@router.get(
    "/api/audit/events",
    response_model=Page[AuditEventOut],
    **op(
        _LIST,
        "List saved changes, newest first.",
        confirm=False,
        collections={"$.items": EVENTS},
    ),
)
async def list_events(
    _person: Annotated[CurrentPerson, require("audit.view")],
    service: Annotated[AuditService, Depends(get_audit_service)],
    limit: Annotated[int, EVENTS.limit_param()] = EVENTS.default_limit,
    cursor: Annotated[str | None, EVENTS.cursor_param()] = None,
    occurred_from: Annotated[
        AwareDatetime | None, Query(description="Only changes saved at or after this time.")
    ] = None,
    occurred_to: Annotated[
        AwareDatetime | None, Query(description="Only changes saved before this time.")
    ] = None,
) -> Page[AuditEventOut]:
    filters = {"occurred_from": occurred_from, "occurred_to": occurred_to}
    after = (
        None
        if cursor is None
        else EVENTS.read_cursor(
            cursor, operation=_LIST, filters=filters, keys=tuple[datetime, uuid.UUID]
        )
    )
    entries = await service.newest(
        limit + 1, occurred_from=occurred_from, occurred_to=occurred_to, after=after
    )
    return EVENTS.cursor_page(
        entries,
        limit=limit,
        total=await service.count(occurred_from=occurred_from, occurred_to=occurred_to),
        operation=_LIST,
        filters=filters,
        key=lambda entry: (entry.occurred_at, entry.id),
        item=_event_out,
    )


def _event_out(entry: AuditEntry) -> AuditEventOut:
    return AuditEventOut(
        id=str(entry.id),
        occurred_at=entry.occurred_at.isoformat(),
        actor_id=str(entry.actor_id),
        acting_as_agent=entry.acting_as_agent,
        operation=entry.operation,
        target=entry.target,
        summary=entry.summary,
        confirmation_id=str(entry.confirmation_id) if entry.confirmation_id is not None else None,
        confirmed_at=entry.confirmed_at.isoformat() if entry.confirmed_at is not None else None,
    )
