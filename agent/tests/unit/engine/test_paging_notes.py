"""A paged tool says how it pages, and a partial answer says what is left, in both modes."""

from __future__ import annotations

import json
from typing import Any

import pytest

from garden.engine import partial_note
from tests.shared.fake_portal import FakePortal
from tests.shared.garden_cli import run_garden

_PATH = "/api/rows"


def _add_list(
    portal: FakePortal, mode: str, page: dict[str, Any], *, default_limit: int | None = None
) -> None:
    rule = {"kind": "paged", "max_items": 100, "mode": {"kind": mode}, "total": "exact"}
    limit = {"type": "integer", "maximum": 100} | (
        {} if default_limit is None else {"default": default_limit}
    )
    portal.extra_paths[_PATH] = {
        "get": {
            "operationId": "files.row.list",
            "parameters": [{"name": "limit", "in": "query", "required": False, "schema": limit}],
            "description": "List rows.",
            "x-agent": {"confirm": False, "tool": True, "save": False},
            "x-permission": "files.view",
            "x-collections": {"$.items": rule},
        }
    }
    portal.extra_replies[_PATH] = page


def _call_mcp(env: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any]]:
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "files_row_list"}},
    ]
    result = run_garden(env, "mcp", stdin="".join(json.dumps(m) + "\n" for m in messages))
    assert result.returncode == 0, result.stderr
    replies = {reply["id"]: reply for reply in map(json.loads, result.stdout.splitlines())}
    tools = {tool["name"]: tool for tool in replies[1]["result"]["tools"]}
    return tools["files_row_list"], replies[2]["result"]


@pytest.mark.parametrize(
    ("mode", "page", "line", "note"),
    [
        (
            "offset",
            {"items": [1, 2], "total": 5, "offset": 0, "next": 2},
            "call again with offset set to next",
            "Showing 2 of 5. This is not the whole list: call again with offset set to 2",
        ),
        (
            "cursor",
            {"items": [1, 2], "total": 5, "offset": None, "next": "abc"},
            "call again with cursor set to next",
            "Showing 2 of 5. This is not the whole list: call again with cursor set to the value",
        ),
    ],
)
def test_the_tool_and_its_partial_result_say_how_to_continue(
    portal: FakePortal,
    logged_in_env: dict[str, str],
    mode: str,
    page: dict[str, Any],
    line: str,
    note: str,
) -> None:
    _add_list(portal, mode, page)
    tool, result = _call_mcp(logged_in_env)
    assert tool["description"].startswith(f"List rows. Paged by {mode}:")
    assert line in tool["description"]
    assert ("start again" in tool["description"]) == (mode == "offset")
    assert result["structuredContent"] == page
    assert result["content"][1]["text"].startswith(note)

    cli = run_garden(logged_in_env, "files", "row", "list", "--json")
    assert json.loads(cli.stdout) == page
    assert note in cli.stderr


def test_a_whole_answer_carries_no_note(portal: FakePortal, logged_in_env: dict[str, str]) -> None:
    _add_list(portal, "offset", {"items": [1, 2], "total": 2, "offset": 0, "next": None})
    _, result = _call_mcp(logged_in_env)
    assert len(result["content"]) == 1


def test_a_note_for_a_last_page_and_for_a_list_with_no_total() -> None:
    rule: dict[str, Any] = {"mode": {"kind": "cursor"}}
    last = {"items": [1], "total": 5, "offset": None, "next": None}
    assert partial_note(rule, last) == (
        "Showing 1 of 5. This is the last page, not the whole list. "
        "Narrow the filters to read further."
    )
    uncounted = {"items": [1], "total": None, "offset": None, "next": "abc"}
    assert str(partial_note(rule, uncounted)).startswith("Showing 1. This is not the whole list")
    assert partial_note(rule, {"items": [1], "total": None, "offset": None, "next": None}) is None
    assert partial_note(None, last) is None


@pytest.mark.parametrize(("default_limit", "size"), [(10, 10), (None, 25)])
def test_the_page_size_comes_from_the_contract(
    portal: FakePortal, logged_in_env: dict[str, str], default_limit: int | None, size: int
) -> None:
    page: dict[str, Any] = {"items": [], "total": 0, "offset": 0, "next": None}
    _add_list(portal, "offset", page, default_limit=default_limit)
    tool, _ = _call_mcp(logged_in_env)
    assert f"one call returns {size} items unless you set limit" in tool["description"]
