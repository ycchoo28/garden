"""Audit database access. Only this module and models.py touch the database."""

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated

from fastapi import Depends
from sqlalchemy import ColumnElement, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit.models import AuditEvent
from app.shared.db import get_session


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, event: AuditEvent) -> None:
        self._session.add(event)

    async def newest(
        self,
        limit: int,
        *,
        occurred_from: datetime | None,
        occurred_to: datetime | None,
        after: tuple[datetime, uuid.UUID] | None,
    ) -> Sequence[AuditEvent]:
        """The newest events in the range, starting below `after`, the last row already seen."""
        query = (
            select(AuditEvent)
            .where(*_between(occurred_from, occurred_to))
            .order_by(AuditEvent.occurred_at.desc(), AuditEvent.id.desc())
            .limit(limit)
        )
        if after is not None:
            query = query.where(tuple_(AuditEvent.occurred_at, AuditEvent.id) < after)
        return (await self._session.scalars(query)).all()

    async def count(self, *, occurred_from: datetime | None, occurred_to: datetime | None) -> int:
        query = select(func.count(AuditEvent.id)).where(*_between(occurred_from, occurred_to))
        return (await self._session.scalars(query)).one()


def _between(
    occurred_from: datetime | None, occurred_to: datetime | None
) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    if occurred_from is not None:
        conditions.append(AuditEvent.occurred_at >= occurred_from)
    if occurred_to is not None:
        conditions.append(AuditEvent.occurred_at < occurred_to)
    return conditions


def get_audit_repository(session: Annotated[AsyncSession, Depends(get_session)]) -> AuditRepository:
    return AuditRepository(session)
