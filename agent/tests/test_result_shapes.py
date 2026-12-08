"""Agents are told the shape of a result before they call: `outputSchema` over MCP, one line in the
tool description and `--help`, and a footer under a partial table."""

from __future__ import annotations

import json
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from garden.engine import Engine
from garden.mcp import handle
from tests.shared.fake_portal import FakePortal
from tests.shared.garden_cli import run_garden

_THING = {
    "type": "object",
    "title": "ThingOut",
    "properties": {
        "title": {"type": "string", "title": "Title"},
        "owner": {"$ref": "#/components/schemas/Owner"},
        "parts": {"type": "array", "items": {"$ref": "#/components/schemas/ThingOut"}},
    },
    "required": ["title", "owner"],
}
_OWNER = {"type": "object", "title": "Owner", "properties": {"name": {"type": "string"}}}
_PAGE = {
    "type": "object",
    "properties": {
        "items": {"type": "array", "items": {"$ref": "#/components/schemas/Owner"}},
        "total": {"type": "integer"},
        "offset": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        "next": {"anyOf": [{"type": "string"}, {"type": "null"}]},
    },
    "required": ["items", "total", "offset", "next"],
}
_COMPONENTS = {"ThingOut": _THING, "Owner": _OWNER, "Page": _PAGE}
_REAL: dict[str, Any] = {
    "title": "Pot",
    "owner": {"name": "Ana"},
    "parts": [{"title": "Lid", "owner": {}}],
}


def _ref(name: str) -> dict[str, str]:
    return {"$ref": f"#/components/schemas/{name}"}


def _json(schema: dict[str, Any]) -> dict[str, Any]:
    return {"content": {"application/json": {"schema": schema}}}


class _Portal(FakePortal):
    """The fake portal, with component schemas for the responses its routes declare."""

    def contract(self) -> dict[str, Any]:
        return {**super().contract(), "components": {"schemas": _COMPONENTS}}


@pytest.fixture
def portal() -> Any:
    fake = _Portal()
    fake.start()
    yield fake
    fake.stop()


def _add(
    portal: FakePortal,
    name: str,
    responses: dict[str, Any],
    reply: Any = None,
    **extra: Any,
) -> None:
    path = f"/api/{name}"
    portal.extra_paths[path] = {
        "get": {
            "operationId": f"files.{name}.read",
            "description": f"Read a {name}.",
            "x-agent": {"confirm": False, "tool": True, "save": False},
            "x-permission": "files.view",
            "responses": responses,
            **extra,
        }
    }
    portal.extra_replies[path] = reply


def _conforms(schema: dict[str, Any], value: object) -> bool:
    validator: Any = Draft202012Validator(schema)
    return bool(validator.is_valid(value))


def _listed(engine: Engine) -> dict[str, dict[str, Any]]:
    reply = handle(engine, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert reply is not None
    return {tool["name"]: tool for tool in reply["result"]["tools"]}


def test_an_object_tool_advertises_a_schema_its_result_conforms_to(
    portal: FakePortal, engine: Engine
) -> None:
    _add(portal, "thing", {"200": _json(_ref("ThingOut"))}, _REAL)
    schema = _listed(engine)["files_thing_read"]["outputSchema"]
    assert schema["type"] == "object"
    # A property named `title` stays, the annotation of that name goes, and refs are local.
    assert schema["properties"]["title"] == {"type": "string"}
    assert schema["properties"]["owner"] == {"$ref": "#/$defs/Owner"}
    assert set(schema["$defs"]) == {"Owner", "ThingOut"}
    Draft202012Validator.check_schema(schema)
    reply = handle(
        engine,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "files_thing_read"},
        },
    )
    assert reply is not None
    assert _conforms(schema, reply["result"]["structuredContent"])
    assert not _conforms(schema, {"title": "Pot", "owner": 1})


@pytest.mark.parametrize(
    "responses",
    [
        {"200": _json({"type": "array", "items": _ref("Owner")})},
        {"200": _json({})},
        {"200": {"content": {"application/octet-stream": {}}}},
        {"204": {"description": "Gone."}},
        {"200": _json(_ref("Owner")), "202": _json(_ref("Owner"))},
        {"200": _json({"anyOf": [_ref("Owner"), {"type": "null"}]})},
    ],
    ids=["array", "untyped download", "binary", "no content", "two successes", "union"],
)
def test_a_result_that_is_not_one_object_advertises_no_schema(
    portal: FakePortal, engine: Engine, responses: dict[str, Any]
) -> None:
    _add(portal, "thing", responses)
    assert "outputSchema" not in _listed(engine)["files_thing_read"]


def test_an_older_protocol_version_gets_no_output_schema(
    portal: FakePortal, logged_in_env: dict[str, str]
) -> None:
    _add(portal, "thing", {"200": _json(_ref("ThingOut"))})
    for version in ("2025-06-18", "2025-03-26"):
        messages = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": version},
            },
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        result = run_garden(
            logged_in_env, "mcp", stdin="".join(json.dumps(m) + "\n" for m in messages)
        )
        tools = json.loads(result.stdout.splitlines()[1])["result"]["tools"]
        described = {tool["name"]: tool for tool in tools}["files_thing_read"]
        assert ("outputSchema" in described) == (version == "2025-06-18")


def test_help_names_what_a_command_returns(
    portal: FakePortal, logged_in_env: dict[str, str]
) -> None:
    _add(portal, "thing", {"200": _json(_ref("ThingOut"))})
    _add(portal, "names", {"200": _json({"type": "array", "items": {"type": "string"}})})
    _add(portal, "owners", {"200": _json({"type": "array", "items": _ref("Owner")})})
    _add(portal, "gone", {"204": {"description": "Gone."}})
    for name, line in (
        ("thing", "Read a thing. Returns {title, owner, parts}."),
        ("names", "Read a names. Returns a list of strings."),
        ("owners", "Read a owners. Returns a list of {name}."),
        ("gone", "Read a gone. Returns nothing."),
    ):
        shown = run_garden(logged_in_env, "files", name, "read", "--help")
        assert shown.returncode == 0, shown.stderr
        # argparse wraps the description to the terminal's width.
        assert line in " ".join(shown.stdout.split())


def _add_page(portal: FakePortal, mode: str, page: dict[str, Any]) -> None:
    rule = {"kind": "paged", "max_items": 100, "mode": {"kind": mode}, "total": "exact"}
    way_on = {"name": mode, "in": "query", "required": False, "schema": {"type": "string"}}
    _add(
        portal,
        "page",
        {"200": _json(_ref("Page"))},
        page,
        parameters=[way_on],
        **{"x-collections": {"$.items": rule}},
    )


def test_a_paged_tool_names_its_fields_once_with_the_paging_line(
    portal: FakePortal, engine: Engine, logged_in_env: dict[str, str]
) -> None:
    _add_page(portal, "cursor", {"items": [], "total": 0, "offset": None, "next": None})
    line = "Read a page. Returns {items, total, offset, next}. Paged by cursor:"
    assert _listed(engine)["files_page_read"]["description"].startswith(line)
    shown = " ".join(run_garden(logged_in_env, "files", "page", "read", "--help").stdout.split())
    assert line in shown
    assert shown.count("Returns {items") == 1


@pytest.mark.parametrize(("mode", "following"), [("cursor", "eyJhIjoxfQ=="), ("offset", 1)])
def test_a_partial_table_ends_with_the_flag_that_reads_on(
    portal: FakePortal, logged_in_env: dict[str, str], mode: str, following: str | int
) -> None:
    page = {"items": [{"name": "Ana"}], "total": 3, "offset": None, "next": following}
    _add_page(portal, mode, page)
    shown = run_garden(logged_in_env, "files", "page", "read")
    assert shown.returncode == 0, shown.stderr
    footer = (
        "Showing 1 of 3. This is not the whole list: "
        f"call again with --{mode} {following} and the same filters."
    )
    assert shown.stdout.splitlines()[-1].startswith(footer)
    assert "1 of 3" not in shown.stdout.splitlines()[:-1]
    assert "Showing" not in shown.stderr

    # The flag the footer names is one the command accepts.
    again = run_garden(logged_in_env, "files", "page", "read", f"--{mode}", str(following))
    assert again.returncode == 0, again.stderr

    as_json = run_garden(logged_in_env, "files", "page", "read", "--json")
    assert json.loads(as_json.stdout) == page


def test_a_whole_list_keeps_its_row_count(
    portal: FakePortal, logged_in_env: dict[str, str]
) -> None:
    _add_page(portal, "offset", {"items": [{"name": "Ana"}], "total": 1, "offset": 0, "next": None})
    shown = run_garden(logged_in_env, "files", "page", "read")
    assert shown.stdout.splitlines()[-1] == "1 of 1"
