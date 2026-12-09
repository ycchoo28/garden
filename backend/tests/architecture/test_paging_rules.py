"""The collection rules refuse impossible declarations when they are created."""

from collections.abc import Callable
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy import Column, Integer, MetaData, String, Table, UniqueConstraint

from app.shared.db import tie_breaker_problem
from app.shared.errors import Unprocessable
from app.shared.operations import op
from app.shared.paging import (
    Bounded,
    Cursor,
    Export,
    External,
    NoIndex,
    Offset,
    Paged,
)


def _paged(**changes: Any) -> Paged:
    values: dict[str, Any] = {
        "table": "demo.row",
        "growth": "time",
        "sort": ("made_at desc", "id desc"),
        "index": "ix_row",
    }
    return Paged(**(values | changes))


@pytest.mark.parametrize(
    "build",
    [
        lambda: Bounded(cap=0, reason="fixed"),
        lambda: Bounded(cap=3, reason=" "),
        lambda: External(reason=""),
        lambda: Export(reason=""),
        lambda: NoIndex(narrowed_by="", reason="small"),
        lambda: NoIndex(narrowed_by="owner_id", reason=""),
        lambda: Offset(max_offset=0),
        lambda: Cursor(reason=""),
        lambda: _paged(table="row"),
        lambda: _paged(growth="weekly"),
        lambda: _paged(sort=()),
        lambda: _paged(sort=("made_at", "id")),
        lambda: _paged(index=""),
        lambda: _paged(total="roughly"),
        lambda: _paged(growth="people", total="none", sort=("name", "id")),
        lambda: _paged(max_items=0),
        lambda: _paged(max_items=101),
        lambda: op("demo.row.list", "List.", confirm=False, collections={"items": _paged()}),
        lambda: op("demo.row.list", "List.", confirm=False, collections={"$": _paged()}),
    ],
)
def test_an_impossible_declaration_is_refused(build: Callable[[], object]) -> None:
    with pytest.raises(ValueError):
        build()


def test_the_contract_carries_every_declared_field() -> None:
    meta = op("demo.row.list", "List.", confirm=False, collections={"$.items": _paged()})
    assert meta["openapi_extra"]["x-collections"]["$.items"] == {
        "kind": "paged",
        "table": "demo.row",
        "growth": "time",
        "sort": ["made_at desc", "id desc"],
        "index": "ix_row",
        "mode": {"kind": "offset", "max_offset": 10_000},
        "total": "exact",
        "max_items": 100,
    }


class _Body(BaseModel):
    names: Bounded(cap=2, reason="two sides").list_of(str)  # pyright: ignore[reportInvalidTypeForm]


def test_a_bounded_list_states_its_cap_and_refuses_more() -> None:
    assert _Body.model_json_schema()["properties"]["names"]["maxItems"] == 2
    with pytest.raises(ValidationError, match=r"reason='two sides'.*Raise the cap"):
        TypeAdapter(_Body).validate_python({"names": ["a", "b", "c"]})


def test_the_sort_must_end_in_a_unique_column() -> None:
    metadata = MetaData(schema="demo")
    Table(
        "row",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("code", String, nullable=False),
        Column("alias", String, nullable=True),
        Column("name", String, nullable=False),
        UniqueConstraint("code"),
        UniqueConstraint("alias"),
    )
    for sort in (["name", "id desc"], ["code"]):
        assert tie_breaker_problem("demo.row", sort, [metadata]) is None
    for sort in (["id", "name"], ["alias"], ["missing"]):
        assert "unique column" in str(tie_breaker_problem("demo.row", sort, [metadata]))
    assert "not in any" in str(tie_breaker_problem("demo.gone", ["id"], [metadata]))


def test_a_cursor_only_continues_the_same_list_and_filters() -> None:
    rule = _paged(mode=Cursor(reason="new rows arrive at the top"))
    rows = [(datetime.fromisoformat("2026-01-02T08:00:00+08:00"), UUID(int=n)) for n in (2, 1)]
    since = datetime.fromisoformat("2026-01-01T08:00:00+08:00")
    page = rule.cursor_page(
        rows,
        limit=1,
        total=2,
        operation="demo.row.list",
        filters={"since": since, "until": None},
        key=lambda row: row,
        item=lambda row: str(row[1]),
    )
    token = page.next
    assert isinstance(token, str)
    keys = tuple[datetime, UUID]
    same_instant = datetime.fromisoformat("2026-01-01T00:00:00+00:00")
    assert (
        rule.read_cursor(
            token, operation="demo.row.list", filters={"since": same_instant}, keys=keys
        )
        == rows[0]
    )
    for cursor, operation, filters in (
        (token, "demo.other.list", {"since": since}),
        (token, "demo.row.list", {}),
        ("not a cursor", "demo.row.list", {"since": since}),
        ("", "demo.row.list", {"since": since}),
        ("e30=", "demo.row.list", {"since": since}),
    ):
        with pytest.raises(Unprocessable) as refused:
            rule.read_cursor(cursor, operation=operation, filters=filters, keys=keys)
        assert [error.field for error in refused.value.errors or []] == ["query.cursor"]


def test_an_offset_page_never_points_past_the_maximum_offset() -> None:
    rule = _paged(mode=Offset(max_offset=100))
    more = list(range(11))
    assert rule.offset_page(more, limit=10, offset=90, total=500).next == 100
    assert rule.offset_page(more, limit=10, offset=95, total=500).next is None
    assert rule.offset_page(more, limit=10, offset=100, total=500).next is None
    assert rule.offset_page(more[:10], limit=10, offset=0, total=10).next is None
    with pytest.raises(ValueError):
        _paged(mode=Cursor(reason="new rows")).offset_page(more, limit=10, offset=0, total=None)
