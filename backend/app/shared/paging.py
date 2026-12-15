"""How every list in a response stays a sensible size (ADR 0035).

Ask one question of each list: can it get too big to send in one go, and if so, what do we do?
Take the first answer that fits.

1. An outside standard fixes its shape, so it cannot be paged: `External`.
2. It is useless unless complete, so it is always sent whole: `Export`.
3. It never gets big, so it is sent whole, with a cap that the response enforces: `Bounded`.
4. Otherwise it grows, so it is sent in pages: `Paged`.

A route declares each list with `op(..., collections={path: rule})`, and the contract publishes the
declaration as `x-collections`. Each rule checks itself when it is created, so a mistake stops the
app before it serves anything.
"""

import base64
import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import Query
from pydantic import AfterValidator, BaseModel, Field, TypeAdapter
from pydantic_core import to_jsonable_python

from app.shared.errors import FieldError, Unprocessable

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
DEFAULT_MAX_OFFSET = 10_000
_TABLE_PATTERN = re.compile(r"[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*")


class Page[Item](BaseModel):
    """One page of a `Paged` list.

    In offset mode `offset` is where this page starts and `next` is the next offset. In cursor mode
    `offset` is null and `next` is an opaque token. `next` is null on the last page, and in offset
    mode also on the last page before the maximum offset. `total` is null only for a list declared
    with no total.
    """

    items: list[Item]
    total: int | None
    offset: int | None
    next: int | str | None


def _require_text(value: str, what: str) -> None:
    if not value.strip():
        raise ValueError(f"{what} must not be empty.")


@dataclass(frozen=True)
class Bounded:
    """A list that never gets big. `reason` is the code rule or business fact that keeps it so.

    Set `cap` with headroom above today's real size, unless the code itself fixes the size.
    """

    cap: int
    reason: str

    def __post_init__(self) -> None:
        if self.cap < 1:
            raise ValueError("A Bounded cap must be 1 or more.")
        _require_text(self.reason, "A Bounded reason")

    def list_of(self, item: type) -> Any:
        """The response type of this list. It refuses an oversized list and never truncates one."""
        return Annotated[
            list[item],
            AfterValidator(self._enforce),
            Field(json_schema_extra={"maxItems": self.cap}),
        ]

    def _enforce[Value](self, items: list[Value]) -> list[Value]:
        if len(items) > self.cap:
            raise ValueError(
                f"{self!r} was broken by {len(items)} items. Raise the cap or declare it Paged."
            )
        return items

    def to_contract(self) -> dict[str, Any]:
        return {"kind": "bounded", **asdict(self)}


@dataclass(frozen=True)
class External:
    """A list whose shape an outside standard fixes, so it cannot be paged."""

    reason: str

    def __post_init__(self) -> None:
        _require_text(self.reason, "An External reason")

    def to_contract(self) -> dict[str, Any]:
        return {"kind": "external", **asdict(self)}


@dataclass(frozen=True)
class Export:
    """A list that is useless unless complete, so it is always whole."""

    reason: str

    def __post_init__(self) -> None:
        _require_text(self.reason, "An Export reason")

    def to_contract(self) -> dict[str, Any]:
        return {"kind": "export", **asdict(self)}


@dataclass(frozen=True)
class NoIndex:
    """Why a list needs no index for its sort: a required filter narrows it to a small set first."""

    narrowed_by: str
    reason: str

    def __post_init__(self) -> None:
        _require_text(self.narrowed_by, "NoIndex.narrowed_by")
        _require_text(self.reason, "A NoIndex reason")


@dataclass(frozen=True)
class Offset:
    """Page numbers. The default."""

    max_offset: int = DEFAULT_MAX_OFFSET

    def __post_init__(self) -> None:
        if self.max_offset < 1:
            raise ValueError("Offset.max_offset must be 1 or more.")


@dataclass(frozen=True)
class Cursor:
    """Continue after the last row seen. Needs a reason, such as new rows arriving at the top."""

    reason: str

    def __post_init__(self) -> None:
        _require_text(self.reason, "A Cursor reason")


@dataclass(frozen=True, kw_only=True)
class Paged:
    """A list that grows, sent in pages.

    `table` is the `schema.table` of the listed rows. `sort` is the order, such as
    `("occurred_at desc", "id desc")`, and ends in a column that is unique in that table.
    `index` names the index that matches the sort exactly, or says why none is needed.
    """

    table: str
    growth: Literal["people", "time"]
    sort: tuple[str, ...]
    index: str | NoIndex
    mode: Offset | Cursor = Offset()
    total: Literal["exact", "none"] = "exact"
    max_items: int = MAX_LIMIT

    def __post_init__(self) -> None:
        if _TABLE_PATTERN.fullmatch(self.table) is None:
            raise ValueError(f"Paged.table must be schema.table, not {self.table!r}.")
        if self.growth not in ("people", "time"):
            raise ValueError(f"Paged.growth must be people or time, not {self.growth!r}.")
        if not self.sort or not all(key.strip() for key in self.sort):
            raise ValueError("Paged.sort must name at least one column, ending in a unique one.")
        if self.total not in ("exact", "none"):
            raise ValueError(f"Paged.total must be exact or none, not {self.total!r}.")
        if self.total == "none" and self.growth != "time":
            raise ValueError("Only a list that grows with time may have no total.")
        if self.growth == "time" and not self.sort[0].lower().endswith(" desc"):
            raise ValueError("A list that grows with time is sorted newest first.")
        if not 1 <= self.max_items <= MAX_LIMIT:
            raise ValueError(f"Paged.max_items must be from 1 to {MAX_LIMIT}.")
        if isinstance(self.index, str):
            _require_text(self.index, "Paged.index")

    def to_contract(self) -> dict[str, Any]:
        mode = "offset" if isinstance(self.mode, Offset) else "cursor"
        return {
            "kind": "paged",
            **asdict(self),
            "sort": list(self.sort),
            "mode": {"kind": mode, **asdict(self.mode)},
        }

    # The query parameters of the route. A list takes `limit`, and `offset` or `cursor` by its mode.

    @property
    def default_limit(self) -> int:
        return min(DEFAULT_LIMIT, self.max_items)

    def limit_param(self) -> Any:
        return Query(ge=1, le=self.max_items, description="How many items one page holds.")

    def offset_param(self) -> Any:
        if not isinstance(self.mode, Offset):
            raise ValueError("Only an offset-paged list takes an offset.")
        return Query(
            ge=0,
            le=self.mode.max_offset,
            description="How many items to skip: the `next` value of the page before.",
        )

    def cursor_param(self) -> Any:
        if not isinstance(self.mode, Cursor):
            raise ValueError("Only a cursor-paged list takes a cursor.")
        return Query(
            max_length=2000,
            description="The `next` value of the page before. Leave it out for the first page.",
        )

    # Building a page. The repository reads `limit + 1` rows, so the page knows if more follow.

    def offset_page[Item](
        self, rows: Sequence[Item], *, limit: int, offset: int, total: int | None
    ) -> Page[Item]:
        # The walk stops at the maximum offset: `next` never names an offset the route refuses.
        following = offset + limit
        more = len(rows) > limit and following <= self._max_offset()
        return Page[Item](
            items=list(rows[:limit]), total=total, offset=offset, next=following if more else None
        )

    def _max_offset(self) -> int:
        if not isinstance(self.mode, Offset):
            raise ValueError("Only an offset-paged list builds an offset page.")
        return self.mode.max_offset

    def cursor_page[Row, Item](
        self,
        rows: Sequence[Row],
        *,
        limit: int,
        total: int | None,
        operation: str,
        filters: Mapping[str, object],
        key: Callable[[Row], tuple[object, ...]],
        item: Callable[[Row], Item],
    ) -> Page[Item]:
        """`key` gives a row's values for the sort columns, in order."""
        shown = rows[:limit]
        next_cursor = None
        if len(rows) > limit:
            token = {
                "f": self._fingerprint(operation, filters),
                "k": to_jsonable_python(key(shown[-1])),
            }
            next_cursor = base64.urlsafe_b64encode(json.dumps(token).encode()).decode()
        return Page[Item](
            items=[item(row) for row in shown], total=total, offset=None, next=next_cursor
        )

    def read_cursor[Keys](
        self,
        cursor: str,
        *,
        operation: str,
        filters: Mapping[str, object],
        keys: type[Keys],
    ) -> Keys:
        """The sort values of the last row seen, as the tuple type `keys`.

        A cursor carries no authority: the route authorises every request again.
        """
        try:
            token = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
            if token["f"] != self._fingerprint(operation, filters):
                raise ValueError("another list or other filters")
            return TypeAdapter(keys).validate_json(json.dumps(token["k"]))
        except (ValueError, KeyError, TypeError) as error:
            raise Unprocessable(
                "One or more fields are invalid.",
                errors=[
                    FieldError(
                        field="query.cursor",
                        message="This cursor does not belong to this list with these filters. "
                        "Start again without a cursor.",
                    )
                ],
                code="cursor_mismatch",
            ) from error

    def _fingerprint(self, operation: str, filters: Mapping[str, object]) -> str:
        applied = {
            # The same instant written with another offset is the same filter.
            name: value.astimezone(UTC) if isinstance(value, datetime) else value
            for name, value in filters.items()
            if value is not None
        }
        text = json.dumps(
            to_jsonable_python([operation, self.sort, applied]), sort_keys=True, ensure_ascii=True
        )
        return hashlib.sha256(text.encode()).hexdigest()[:16]


CollectionRule = Bounded | External | Export | Paged
