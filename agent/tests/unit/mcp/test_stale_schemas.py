"""A contract that changes while a conversation is open: the tools an agent holds go stale."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from io import StringIO
from typing import Any

import pytest

from garden.engine import Engine
from garden.mcp import handle, serve
from garden.shared import GardenError
from tests.shared.fake_portal import FakePortal

NOTES = "/api/notes"
LIST_CHANGED = "notifications/tools/list_changed"


def _notes(*required: str) -> dict[str, Any]:
    """A write whose body needs the named text fields."""
    schema = {
        "type": "object",
        "properties": {name: {"type": "string", "maxLength": 20} for name in required},
        "required": list(required),
    }
    return {
        NOTES: {
            "post": {
                "operationId": "notes.note.create",
                "description": "Create a note.",
                "x-agent": {"confirm": False, "tool": True, "save": True},
                "x-permission": "files.view",
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": schema}},
                },
            }
        }
    }


def _change_contract(portal: FakePortal) -> None:
    portal.extra_paths = _notes("title", "owner")
    portal.version = "v3"


def _request(request_id: int, method: str, params: dict[str, Any] | None = None) -> str:
    return json.dumps(
        {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
    )


def _create(request_id: int, body: dict[str, Any]) -> str:
    params = {"name": "notes_note_create", "arguments": {"body": body}}
    return _request(request_id, "tools/call", params)


def _serve(engine: Engine, lines: Iterator[str]) -> list[dict[str, Any]]:
    stdout = StringIO()
    serve(engine, lines, stdout, StringIO())  # type: ignore[arg-type]
    return [json.loads(line) for line in stdout.getvalue().splitlines()]


def _error(message: dict[str, Any]) -> dict[str, Any]:
    assert message["result"]["isError"] is True, message
    return json.loads(message["result"]["content"][0]["text"])["error"]


def test_a_failed_write_refreshes_the_contract_and_is_not_sent_again(
    portal: FakePortal, engine: Engine
) -> None:
    portal.extra_paths = _notes("title")
    tool = engine.find_tool("notes.note.create")
    _change_contract(portal)
    portal.extra_statuses[NOTES] = 422
    fetched = portal.contract_fetches

    with pytest.raises(GardenError) as failure:
        engine.call(tool, {"body": {"title": "a"}})

    assert failure.value.status == 422
    assert portal.contract_fetches == fetched + 1
    assert engine.contract_version() == "v3"
    assert portal.extra_calls == [f"POST {NOTES}"]


def test_a_contract_that_cannot_be_read_keeps_the_original_failure(
    portal: FakePortal, engine: Engine
) -> None:
    portal.extra_paths = _notes("title")
    tool = engine.find_tool("notes.note.create")
    _change_contract(portal)
    portal.contract_down = True
    portal.extra_statuses[NOTES] = 409

    with pytest.raises(GardenError) as failure:
        engine.call(tool, {"body": {"title": "a"}})

    assert failure.value.status == 409


def test_only_the_stdio_server_promises_list_changes(engine: Engine) -> None:
    replies = _serve(engine, iter([_request(1, "initialize")]))
    assert replies[0]["result"]["capabilities"]["tools"] == {"listChanged": True}

    hosted = handle(engine, json.loads(_request(1, "initialize")))
    assert hosted is not None
    assert hosted["result"]["capabilities"]["tools"] == {"listChanged": False}


def test_the_client_is_told_when_the_rebuilt_tool_list_differs(
    portal: FakePortal, engine: Engine
) -> None:
    portal.extra_paths = _notes("title")

    def lines() -> Iterator[str]:
        yield _request(1, "tools/list")
        yield _create(2, {"title": "same contract"})
        _change_contract(portal)
        portal.extra_statuses[NOTES] = 422
        yield _create(3, {"title": "old fields"})
        yield _request(4, "ping")

    messages = _serve(engine, lines())

    assert [m.get("method") or m["id"] for m in messages] == [1, 2, LIST_CHANGED, 3, 4]


def test_a_call_that_does_not_fit_the_current_schema_never_reaches_the_api(
    portal: FakePortal, engine: Engine
) -> None:
    portal.extra_paths = _notes("title")

    def lines() -> Iterator[str]:
        yield _request(1, "tools/list")
        _change_contract(portal)
        yield _create(2, {"title": "x" * 21})

    messages = _serve(engine, lines())

    assert messages[1] == {"jsonrpc": "2.0", "method": LIST_CHANGED}
    error = _error(messages[2])
    assert error["title"] == "Invalid tool arguments"
    assert {item["field"] for item in error["errors"]} == {"body.title", "body.owner"}
    assert error["inputSchema"]["properties"]["body"]["required"] == ["title", "owner"]
    assert "xxx" not in json.dumps(error["errors"])
    assert portal.extra_calls == []


_CASES: list[tuple[dict[str, Any], list[Any], list[Any]]] = [
    ({"type": "integer", "minimum": 1, "maximum": 5}, [1, 5, 2.0], [0, 6, 1.5, "2", True]),
    ({"type": "number", "exclusiveMinimum": 0}, [0.1], [0, "1"]),
    ({"anyOf": [{"type": "string", "minLength": 2}, {"type": "null"}]}, ["ab", None], ["a", 3]),
    ({"type": "string", "enum": ["a", "b"]}, ["a"], ["c"]),
    ({"const": "a"}, ["a"], ["b"]),
    ({"type": "string", "pattern": "^\\d{4}$"}, ["2026"], ["26"]),
    ({"type": "string", "pattern": "^\\p{L}+$"}, ["a", "1"], []),
    ({"type": "string", "format": "date"}, ["2026-01-31"], ["2026-13-01"]),
    ({"type": "string", "format": "date-time"}, ["2026-01-31T10:00:00Z"], ["noon"]),
    ({"type": "string", "format": "uuid"}, ["12345678-1234-5678-1234-567812345678"], ["1"]),
    ({"type": "array", "items": {"type": "string"}, "maxItems": 1}, [["a"]], [[1], ["a", "b"]]),
    (
        {"type": "object", "properties": {"a": {}}, "additionalProperties": False},
        [{"a": 1}],
        [{"b": 1}, []],
    ),
]


@pytest.mark.parametrize(("schema", "fits", "misfits"), _CASES)
def test_local_checks_follow_the_schema_words_the_portal_uses(
    portal: FakePortal,
    make_engine: Callable[..., Engine],
    schema: dict[str, Any],
    fits: list[Any],
    misfits: list[Any],
) -> None:
    extra = _notes("value")
    body = extra[NOTES]["post"]["requestBody"]["content"]["application/json"]["schema"]
    body["properties"]["value"] = schema
    portal.extra_paths = extra
    engine = make_engine()

    def refused(value: Any) -> bool:
        reply = handle(engine, json.loads(_create(1, {"value": value})))
        assert reply is not None
        return reply["result"]["isError"]

    assert [value for value in fits if refused(value)] == []
    assert [value for value in misfits if not refused(value)] == []
