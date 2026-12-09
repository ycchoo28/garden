"""The traversal helper passes a correct list in both modes and fails a broken one."""

from datetime import date
from typing import Annotated

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.shared.errors import install_problem_handlers
from app.shared.operations import op
from app.shared.paging import Cursor, Page, Paged
from tests.paging import assert_pages_through

pytestmark = pytest.mark.asyncio(loop_scope="session")

_BY_OFFSET = Paged(table="demo.row", growth="people", sort=("rank", "id"), index="ix_row")
_BY_CURSOR = Paged(
    table="demo.row",
    growth="time",
    sort=("made_on desc", "id desc"),
    index="ix_row",
    mode=Cursor(reason="new rows arrive at the top"),
)
# Two rows share each day, so only the tie-breaker orders them.
_ROWS = [(date(2026, 1, 1 + number // 2), number) for number in range(7)]
_NEWEST = sorted(_ROWS, reverse=True)


def _app(*, skips: int = 0) -> FastAPI:
    """`skips` leaves rows out between pages, the bug the helper must see."""
    app = FastAPI(openapi_url="/api/openapi.json")
    install_problem_handlers(app)

    @app.get(
        "/by-offset",
        **op("demo.row.rank", "List.", confirm=False, collections={"$.items": _BY_OFFSET}),
    )
    def by_offset(
        limit: Annotated[int, _BY_OFFSET.limit_param()] = 25,
        offset: Annotated[int, _BY_OFFSET.offset_param()] = 0,
    ) -> Page[dict[str, str]]:
        rows = [{"id": str(number)} for _, number in _ROWS][offset + (skips if offset else 0) :]
        return _BY_OFFSET.offset_page(
            rows[: limit + 1], limit=limit, offset=offset, total=len(_ROWS)
        )

    @app.get(
        "/by-cursor",
        **op("demo.row.list", "List.", confirm=False, collections={"$.items": _BY_CURSOR}),
    )
    def by_cursor(
        limit: Annotated[int, _BY_CURSOR.limit_param()] = 25,
        cursor: Annotated[str | None, _BY_CURSOR.cursor_param()] = None,
        made_from: date | None = None,
        made_to: date | None = None,
    ) -> Page[dict[str, str]]:
        filters = {"made_from": made_from, "made_to": made_to}
        rows = [
            row
            for row in _NEWEST
            if (made_from is None or row[0] >= made_from) and (made_to is None or row[0] < made_to)
        ]
        total = len(rows)
        if cursor is not None:
            after = _BY_CURSOR.read_cursor(
                cursor, operation="demo.row.list", filters=filters, keys=tuple[date, int]
            )
            rows = [row for row in rows if row < after]
        return _BY_CURSOR.cursor_page(
            rows[: limit + 1],
            limit=limit,
            total=total,
            operation="demo.row.list",
            filters=filters,
            key=lambda row: row,
            item=lambda row: {"id": str(row[1])},
        )

    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


async def test_a_correct_list_passes_in_both_modes() -> None:
    async with _client(_app()) as client:
        await assert_pages_through(client, "/by-offset", [str(number) for _, number in _ROWS])
        await assert_pages_through(
            client,
            "/by-cursor",
            [str(number) for day, number in _NEWEST if day < date(2026, 1, 4)],
            params={"made_to": "2026-01-04"},
            other_params={"made_to": "2026-01-03"},
        )


async def test_a_list_that_skips_rows_fails() -> None:
    async with _client(_app(skips=1)) as client:
        with pytest.raises(AssertionError):
            await assert_pages_through(client, "/by-offset", [str(number) for _, number in _ROWS])
