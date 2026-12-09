"""`garden mcp` over stdin and stdout, as an agent's client runs it."""

from __future__ import annotations

import json
import uuid
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from garden.mcp.server import serve
from garden.trace_contract import (
    GARDEN_CONTENT_CAPTURED,
    GARDEN_EVAL_RUN_ID,
    GARDEN_EVAL_RUN_ID_ENV,
    GARDEN_EVAL_TRIAL_ID,
    GARDEN_EVAL_TRIAL_ID_ENV,
    GEN_AI_CAPTURE_CONTENT_ENV,
    GEN_AI_INPUT_MESSAGES,
    GEN_AI_OPERATION_NAME,
    GEN_AI_OUTPUT_MESSAGES,
    GEN_AI_TOOL_CALL_ARGUMENTS,
    GEN_AI_TOOL_CALL_RESULT,
)
from tests.shared.fake_portal import GOOD_TOKEN, FakePortal
from tests.shared.garden_cli import as_json, run_garden, store_token

SHA = "ab" * 32


def _serve(env: dict[str, str], messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    stdin = "".join(json.dumps(message) + "\n" for message in messages)
    result = run_garden(env, "mcp", stdin=stdin)
    assert result.returncode == 0, result.stderr
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def _by_id(replies: list[dict[str, Any]], request_id: int) -> dict[str, Any]:
    for reply in replies:
        if reply.get("id") == request_id:
            return reply
    raise AssertionError(f"no reply for {request_id}")


def test_initialize_then_tools_list_has_the_hint_shapes(
    portal: FakePortal, env: dict[str, str]
) -> None:
    store_token(env, portal.url, GOOD_TOKEN)
    replies = _serve(
        env,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ],
    )
    init = _by_id(replies, 1)["result"]
    assert init["serverInfo"]["name"] == "garden"
    tools = {tool["name"]: tool for tool in _by_id(replies, 2)["result"]["tools"]}

    assert tools["files_file_read"]["annotations"]["readOnlyHint"] is True
    save = tools["knowledge_batch_upload"]["annotations"]
    assert save["readOnlyHint"] is False
    assert save["destructiveHint"] is False
    delete = tools["files_file_delete"]["annotations"]
    assert delete["readOnlyHint"] is False
    assert delete["destructiveHint"] is True
    assert tools["files_file_delete"]["inputSchema"]["required"] == ["sha256"]
    assert not any("chat_completion" in name for name in tools)


def test_tools_call_returns_structured_results_and_structured_errors(
    portal: FakePortal, env: dict[str, str], tmp_path: Path
) -> None:
    store_token(env, portal.url, GOOD_TOKEN)
    receipt = tmp_path / "receipt.pdf"
    receipt.write_bytes(b"%PDF-1.4 receipt")
    refused = {"field": "title", "message": "Taken."}
    portal.extra_paths = {
        "/api/notes": {
            "post": {
                "operationId": "notes.note.create",
                "x-agent": {"confirm": False, "tool": True, "save": True},
                "x-permission": "files.view",
            }
        }
    }
    portal.extra_statuses["/api/notes"] = 422
    portal.extra_replies["/api/notes"] = {
        "title": "Validation failed",
        "code": "note_invalid",
        "errors": [refused],
    }
    replies = _serve(
        env,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "files_file_upload", "arguments": {"path": str(receipt)}},
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "knowledge_batch_upload",
                    "arguments": {
                        "batch_id": str(uuid.uuid4()),
                        "path": str(receipt),
                        "translation_group": "x" * 201,
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "files_file_delete", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "agent_model_chat_completion", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "notes_note_create", "arguments": {}},
            },
        ],
    )
    uploaded = _by_id(replies, 1)["result"]
    assert uploaded["isError"] is False
    assert uploaded["structuredContent"]["sha256"]

    invalid = _by_id(replies, 2)["result"]
    assert invalid["isError"] is True
    error = json.loads(invalid["content"][0]["text"])["error"]
    assert error["errors"] == [{"field": "translation_group", "message": "The maxLength is 200."}]

    missing = _by_id(replies, 3)["result"]
    assert missing["isError"] is True
    assert json.loads(missing["content"][0]["text"])["error"]["errors"] == [
        {"field": "sha256", "message": "Field required."}
    ]

    from_portal = json.loads(_by_id(replies, 5)["result"]["content"][0]["text"])["error"]
    assert from_portal["status"] == 422
    assert from_portal["code"] == "note_invalid"
    assert from_portal["errors"] == [refused]

    unknown = _by_id(replies, 4)["result"]
    assert unknown["isError"] is True
    assert "tools/list" in json.loads(unknown["content"][0]["text"])["error"]["fix"]


def test_a_signed_out_server_says_what_to_do(portal: FakePortal, env: dict[str, str]) -> None:
    replies = _serve(env, [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
    error = _by_id(replies, 1)["error"]
    assert error["data"]["title"] == "Not signed in"
    assert "garden login" in error["data"]["fix"]


def test_a_non_json_line_gets_a_parse_error_and_the_server_carries_on(
    portal: FakePortal, env: dict[str, str]
) -> None:
    result = run_garden(env, "mcp", stdin='not json\n{"jsonrpc":"2.0","id":5,"method":"ping"}\n')
    assert result.returncode == 0, result.stderr
    replies = [as_json(line) for line in result.stdout.splitlines()]
    assert replies[0]["error"]["code"] == -32700
    assert replies[1] == {"jsonrpc": "2.0", "id": 5, "result": {}}


def test_a_json_value_that_is_not_a_message_gets_an_error_and_the_server_carries_on(
    portal: FakePortal, env: dict[str, str]
) -> None:
    stdin = '[1, 2]\n"text"\nnull\n{"jsonrpc":"2.0","id":7,"method":"tools/call","params":[1]}\n'
    stdin += '{"jsonrpc":"2.0","id":8,"method":"ping"}\n'
    result = run_garden(env, "mcp", stdin=stdin)
    assert result.returncode == 0, result.stderr
    replies = [as_json(line) for line in result.stdout.splitlines()]
    assert [reply["error"]["code"] for reply in replies[:3]] == [-32600, -32600, -32600]
    assert replies[3]["error"]["code"] == -32602
    assert replies[3]["id"] == 7
    assert replies[4] == {"jsonrpc": "2.0", "id": 8, "result": {}}


def test_an_explicit_null_params_means_no_params_on_stdio(
    portal: FakePortal, env: dict[str, str]
) -> None:
    store_token(env, portal.url, GOOD_TOKEN)
    replies = _serve(
        env,
        [
            {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": None},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": None},
        ],
    )
    assert _by_id(replies, 1) == {"jsonrpc": "2.0", "id": 1, "result": {}}
    listing = _by_id(replies, 2)
    assert "error" not in listing
    assert any(tool["name"] == "files_file_read" for tool in listing["result"]["tools"])


@pytest.mark.parametrize("params", [[], 0, "", False])
def test_falsy_params_mean_no_params_on_stdio_as_on_main(
    portal: FakePortal, env: dict[str, str], params: object
) -> None:
    store_token(env, portal.url, GOOD_TOKEN)
    replies = _serve(env, [{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": params}])
    assert _by_id(replies, 1) == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_truthy_non_object_params_are_refused_on_stdio(
    portal: FakePortal, env: dict[str, str]
) -> None:
    store_token(env, portal.url, GOOD_TOKEN)
    replies = _serve(env, [{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": ["x"]}])
    assert _by_id(replies, 1)["error"]["code"] == -32602


def test_stdio_mcp_traces_each_tool_call(engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)
    monkeypatch.setenv(GARDEN_EVAL_RUN_ID_ENV, "run-stdio")
    monkeypatch.setenv(GARDEN_EVAL_TRIAL_ID_ENV, "trial-stdio")
    messages: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": "files_file_delete", "arguments": {}},
        }
        for request_id in (1, 2)
    ]

    serve(engine, StringIO("\n".join(json.dumps(message) for message in messages)), StringIO())

    spans = exporter.get_finished_spans()
    tool_spans = [
        span
        for span in spans
        if span.attributes is not None
        and span.attributes.get(GEN_AI_OPERATION_NAME) == "execute_tool"
    ]
    assert len(tool_spans) == 2
    for span in tool_spans:
        assert span.name == "files_file_delete"
        assert span.attributes is not None
        assert span.attributes["garden.agent.flag"] is True
        assert span.attributes[GARDEN_CONTENT_CAPTURED] is False
        assert span.attributes[GARDEN_EVAL_RUN_ID] == "run-stdio"
        assert span.attributes[GARDEN_EVAL_TRIAL_ID] == "trial-stdio"
    provider.shutdown()


def test_stdio_mcp_captures_tool_arguments_and_result_when_enabled(
    engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)
    monkeypatch.setenv(GEN_AI_CAPTURE_CONTENT_ENV, "SPAN_ONLY")
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "files_file_read", "arguments": {"sha256": SHA}},
    }

    serve(engine, StringIO(json.dumps(message)), StringIO())

    [tool_span] = [
        span
        for span in exporter.get_finished_spans()
        if span.attributes is not None
        and span.attributes.get(GEN_AI_OPERATION_NAME) == "execute_tool"
    ]
    assert tool_span.attributes is not None
    assert tool_span.attributes[GARDEN_CONTENT_CAPTURED] is True
    assert json.loads(str(tool_span.attributes[GEN_AI_TOOL_CALL_ARGUMENTS])) == {"sha256": SHA}
    assert json.loads(str(tool_span.attributes[GEN_AI_INPUT_MESSAGES])) == {"sha256": SHA}
    assert json.loads(str(tool_span.attributes[GEN_AI_TOOL_CALL_RESULT])) is not None
    assert (
        tool_span.attributes[GEN_AI_OUTPUT_MESSAGES]
        == tool_span.attributes[GEN_AI_TOOL_CALL_RESULT]
    )
    provider.shutdown()
