"""Month close in budgets: a month closes once, never reopens, and never overlaps a line change."""

import asyncio
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.audit import AuditService
from app.core.audit.repository import AuditRepository
from app.core.users import CurrentPerson
from app.core.users.scope import DataScope
from app.modules.budgets.models import MonthClose
from app.modules.budgets.months.repository import MonthRepository
from app.modules.budgets.months.service import MonthsService
from app.shared.db import session_factory
from tests.fakes import FakeIdentity, MovableClock
from tests.support import sign_in

LENA = "lena.fischer@fernhill.example"  # finance
PRIYA = "priya.nair@fernhill.example"  # design manager
# A month far past the seeded year, so the test owns it.
MONTH = "2033-06"


@pytest.mark.asyncio
async def test_finance_closes_a_month_once_and_it_is_listed(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, LENA)
    closed = await client.post(f"/api/budgets/months/{MONTH}/close", json={"reason": "Books sent"})
    assert closed.status_code == 201, closed.text
    assert closed.json()["year_month"] == MONTH
    assert closed.json()["reason"] == "Books sent"

    again = await client.post(f"/api/budgets/months/{MONTH}/close", json={"reason": "Again"})
    assert again.status_code == 409

    listed = (await client.get("/api/budgets/months")).json()
    assert MONTH in [row["year_month"] for row in listed]


@pytest.mark.asyncio
async def test_a_manager_cannot_close_or_list_closed_months(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, PRIYA)
    assert (await client.get("/api/budgets/months")).status_code == 403
    closed = await client.post(f"/api/budgets/months/{MONTH}/close", json={"reason": "Mine"})
    assert closed.status_code == 403


@pytest.mark.asyncio
async def test_a_month_must_be_year_month_and_a_reason_is_required(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, LENA)
    bad_month = await client.post("/api/budgets/months/2033-13/close", json={"reason": "Why"})
    assert bad_month.status_code == 422
    no_reason = await client.post(f"/api/budgets/months/{MONTH}/close", json={"reason": "  "})
    assert no_reason.status_code == 422


async def _wait_for_a_blocked_lock(session: AsyncSession) -> None:
    """Wait until some session waits on the ledger lock, so the race is set up as intended."""
    for _ in range(200):
        waiting = await session.scalar(
            text("select count(*) from pg_locks where locktype = 'advisory' and not granted")
        )
        await session.rollback()
        if waiting:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("No session waited on the ledger lock.")


def _months_service(session: AsyncSession, clock: MovableClock) -> MonthsService:
    return MonthsService(
        MonthRepository(session), AuditService(AuditRepository(session), clock), clock
    )


FINANCE = CurrentPerson(
    id=uuid.uuid4(),
    name="Finance",
    email="finance@example.test",
    department_id=uuid.uuid4(),
    department_code="ops",
    department_name="Operations",
    roles=frozenset(),
    permissions=frozenset(),
    scope=DataScope(all_departments=True, department_ids=frozenset()),
)


@pytest.mark.asyncio
async def test_a_close_waits_for_a_claim_line_change_that_found_the_month_open(
    clean_database: None, clock: MovableClock
) -> None:
    factory = session_factory(get_settings().database_url)
    async with factory() as change, factory() as close, factory() as watcher:
        # The claim line change has read the month as open and has not committed yet.
        assert (
            await _months_service(change, clock).closed_among_for_change(frozenset({MONTH}))
            == frozenset()
        )
        closing = asyncio.create_task(
            _months_service(close, clock).close_month(FINANCE, year_month=MONTH, reason="Books")
        )
        await _wait_for_a_blocked_lock(watcher)
        assert not closing.done()
        await change.commit()
        closed = await asyncio.wait_for(closing, timeout=10)
    assert closed.year_month == MONTH


@pytest.mark.asyncio
async def test_a_claim_line_change_waits_for_a_close_and_then_sees_the_month_closed(
    clean_database: None, clock: MovableClock
) -> None:
    factory = session_factory(get_settings().database_url)
    async with factory() as close, factory() as change, factory() as watcher:
        # The close holds the lock and has written the month, but has not committed yet.
        close_repo = MonthRepository(close)
        await close_repo.lock_months()
        close_repo.add(
            MonthClose(
                year_month=MONTH, closed_at=clock.now(), closed_by=FINANCE.id, reason="Books"
            )
        )
        await close.flush()
        asking = asyncio.create_task(
            _months_service(change, clock).closed_among_for_change(frozenset({MONTH}))
        )
        await _wait_for_a_blocked_lock(watcher)
        assert not asking.done()
        await close_repo.commit()
        assert await asyncio.wait_for(asking, timeout=10) == frozenset({MONTH})
        await change.rollback()
