"""Walks a paged endpoint end to end, to prove every row comes back exactly once (ADR 0035)."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from httpx import AsyncClient

Params = Mapping[str, str | int]


async def assert_pages_through(
    client: AsyncClient,
    path: str,
    expected: Sequence[str],
    *,
    params: Params | None = None,
    other_params: Params | None = None,
    key: Callable[[dict[str, Any]], str] = lambda item: item["id"],
    limit: int = 2,
) -> None:
    """Walk the list at `path` and compare it with `expected`, in the declared order.

    Seed more rows than `limit`, with rows that tie on the first sort column and rows that `params`
    leaves out. A cursor-paged list also needs `other_params`, another filter set that the list
    accepts, to prove that a cursor is refused with it.
    """
    contract = (await client.get("/api/openapi.json")).json()
    rule = contract["paths"][path]["get"]["x-collections"]["$.items"]
    assert len(expected) > limit, "seed more rows than one page holds"
    assert len(set(expected)) == len(expected), "the expected keys repeat"

    first = await _walk(client, path, rule, params or {}, limit, key, len(expected))
    assert len(first) == len(set(first)), f"a row came back twice: {first}"
    assert set(first) == set(expected), (
        f"missing {sorted(set(expected) - set(first))}, extra {sorted(set(first) - set(expected))}"
    )
    assert first == list(expected), f"expected the order {list(expected)}, got {first}"
    again = await _walk(client, path, rule, params or {}, limit, key, len(expected))
    assert again == first, "the order changed between two walks"

    mode = rule["mode"]
    if mode["kind"] == "offset":
        beyond = {**(params or {}), "offset": mode["max_offset"] + 1}
        await _refused(client, path, beyond, "query.offset")
        return
    assert other_params is not None, "give other_params to prove a cursor is bound to its filters"
    page = (await client.get(path, params={**(params or {}), "limit": limit})).json()
    reused = {**other_params, "cursor": page["next"], "limit": limit}
    await _refused(client, path, reused, "query.cursor")


async def _walk(
    client: AsyncClient,
    path: str,
    rule: Mapping[str, Any],
    params: Params,
    limit: int,
    key: Callable[[dict[str, Any]], str],
    count: int,
) -> list[str]:
    by_offset = rule["mode"]["kind"] == "offset"
    total = count if rule["total"] == "exact" else None
    seen: list[str] = []
    position: dict[str, str | int] = {}
    # A list that never ends fails here instead of looping.
    for _ in range(count + 1):
        response = await client.get(path, params={**params, **position, "limit": limit})
        assert response.status_code == 200, response.text
        page = response.json()
        assert page["total"] == total, f"total was {page['total']}, not {total}"
        assert page["offset"] == (len(seen) if by_offset else None)
        assert len(page["items"]) <= limit
        seen += [key(item) for item in page["items"]]
        if page["next"] is None:
            return seen
        assert isinstance(page["next"], int if by_offset else str)
        position = {"offset" if by_offset else "cursor": page["next"]}
    raise AssertionError(f"{path} did not reach its last page")


async def _refused(client: AsyncClient, path: str, params: Params, field: str) -> None:
    response = await client.get(path, params=params)
    assert response.status_code == 422, f"{params} was not refused: {response.text}"
    assert field in [error["field"] for error in response.json()["errors"]]
