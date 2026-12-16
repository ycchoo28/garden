"""`garden mcp`: a stdio MCP server over the same engine as the commands.

Messages are newline-delimited JSON-RPC 2.0. Stdout carries only protocol messages; diagnostics go
to stderr.
Annotations come from the tool: reads say readOnlyHint, ordinary saves say destructiveHint false,
and critical routes say destructiveHint true. A critical call also waits for the person's approval
in the browser, and its link is sent as a log notification meanwhile (ADR 0012). A client that shows
no log notifications, such as dsh, still gets the link: the call's result carries it too.

The portal's contract can change during a conversation. A call that does not fit the current input
schema is answered with the invalid fields and that schema, and the stdio server says when the tool
list it gave out has changed. The hosted endpoint keeps no session, so it makes no such promise.
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from typing import Any, TextIO

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from garden import __version__
from garden.engine import Engine, Notify, Tool, partial_note
from garden.mcp.approval import (
    READ_TOOL,
    WAIT_TOOL,
    WaitCancelled,
    Waiting,
    describe_wait,
    wait_seconds,
)
from garden.mcp.approval import (
    wait as wait_for_approval,
)
from garden.mcp.validation import argument_errors
from garden.shared import ConfirmationRequired, GardenError, as_object, is_object
from garden.trace_contract import (
    GARDEN_AGENT_FLAG,
    GARDEN_CONTENT_CAPTURED,
    GARDEN_EVAL_RUN_ID,
    GARDEN_EVAL_RUN_ID_ENV,
    GARDEN_EVAL_TRIAL_ID,
    GARDEN_EVAL_TRIAL_ID_ENV,
    GEN_AI_CAPTURE_CONTENT_ENV,
    GEN_AI_CAPTURE_SPAN_MODES,
    GEN_AI_INPUT_MESSAGES,
    GEN_AI_OPERATION_NAME,
    GEN_AI_OUTPUT_MESSAGES,
    GEN_AI_TOOL_CALL_ARGUMENTS,
    GEN_AI_TOOL_CALL_RESULT,
    GEN_AI_TOOL_NAME,
)

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26")
# The versions whose tools may declare `outputSchema`.
OUTPUT_SCHEMA_VERSIONS = ("2025-06-18",)
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602


def serve(engine: Engine, stdin: TextIO, stdout: TextIO, stderr: TextIO | None = None) -> int:
    write_lock = threading.Lock()

    def send_locked(message: dict[str, Any]) -> None:
        with write_lock:
            _send(stdout, message)

    notify = _notifier(stdout, stderr or sys.stderr, send_locked=send_locked)
    protocol_version = PROTOCOL_VERSION
    # The tool list the client was last given or told about.
    advertised: list[dict[str, Any]] | None = None
    in_flight: dict[Any, threading.Event] = {}
    in_flight_lock = threading.Lock()
    threads: list[threading.Thread] = []

    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            # Bytes that were not UTF-8 arrive as lone surrogates, which do not encode.
            line.encode("utf-8")
            message = json.loads(line)
        except (UnicodeEncodeError, json.JSONDecodeError):
            send_locked(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": PARSE_ERROR, "message": "Not JSON."},
                }
            )
            continue
        if not is_object(message):
            # A JSON value that is not a message object, such as an array or a number, must not
            # stop the server: it gets an invalid-request reply, and the next line is read.
            send_locked(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": INVALID_REQUEST, "message": "Not a JSON-RPC message."},
                }
            )
            continue
        if message.get("method") == "notifications/cancelled":
            params = message.get("params")
            if is_object(params) and "requestId" in params:
                with in_flight_lock:
                    event = in_flight.get(params["requestId"])
                if event is not None:
                    event.set()
            continue

        if (
            message.get("method") == "tools/call"
            and message.get("id") is not None
            and is_object(message.get("params"))
            and message["params"].get("name") == WAIT_TOOL
        ):
            request_id = message["id"]
            cancelled = threading.Event()
            with in_flight_lock:
                in_flight[request_id] = cancelled

            def _run_wait(
                msg: dict[str, Any] = message,
                req_id: Any = request_id,
                cancel: threading.Event = cancelled,
                proto: str = protocol_version,
            ) -> None:
                try:
                    reply = handle(
                        engine,
                        msg,
                        notify=notify,
                        cancel_event=cancel,
                        protocol_version=proto,
                        list_changed=True,
                        send=send_locked,
                    )
                    if reply is not None:
                        send_locked(reply)
                except WaitCancelled:
                    pass
                finally:
                    with in_flight_lock:
                        in_flight.pop(req_id, None)

            worker = threading.Thread(target=_run_wait, daemon=True)
            worker.start()
            threads.append(worker)
            continue

        reply = handle(
            engine,
            message,
            notify=notify,
            protocol_version=protocol_version,
            list_changed=True,
            send=send_locked,
        )
        if reply is not None and message.get("method") == "initialize" and "result" in reply:
            protocol_version = reply["result"]["protocolVersion"]
        listed = message.get("method") == "tools/list" and reply is not None and "result" in reply
        tools = engine.cached_tools()
        if tools is not None and (listed or advertised is not None):
            current = _describe_all(engine, tools, protocol_version)
            if not listed and current != advertised:
                send_locked({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            advertised = current
        if reply is not None:
            send_locked(reply)

    for worker in threads:
        worker.join()
    return 0


def serve_stdio(engine: Engine) -> int:
    # MCP is UTF-8, but redirected stdio on Windows can start as cp1252.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            errors = "surrogateescape" if stream is sys.stdin else "backslashreplace"
            stream.reconfigure(encoding="utf-8", errors=errors)
    return serve(engine, sys.stdin, sys.stdout)


def _notifier(
    stdout: TextIO,
    stderr: TextIO,
    *,
    send_locked: Any = None,
) -> Notify:
    """Tells the agent's client and the person at the terminal what a tool call is waiting for."""

    def notify(text: str) -> None:
        message = {
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {"level": "notice", "logger": "garden", "data": text},
        }
        if send_locked is not None:
            send_locked(message)
        else:
            _send(stdout, message)
        print(text, file=stderr, flush=True)

    return notify


def handle(
    engine: Engine,
    message: dict[str, Any],
    notify: Notify | None = None,
    cancel_event: threading.Event | None = None,
    protocol_version: str = PROTOCOL_VERSION,
    list_changed: bool = False,
    send: Any = None,
) -> dict[str, Any] | None:
    """One message in, one reply out. Notifications have no id and get no reply.

    `protocol_version` is the one this client agreed on, which the transport keeps. A transport
    sets `list_changed` when it will tell the client that the tool list changed.
    """
    method = message.get("method")
    request_id = message.get("id")
    if request_id is None:
        return None
    raw_params: Any = message.get("params") or {}
    if not is_object(raw_params):
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": INVALID_PARAMS, "message": "Params must be an object."},
        }
    try:
        if method == "initialize":
            result = _initialize(raw_params, list_changed=list_changed)
        else:
            result = _dispatch(
                engine, str(method), raw_params, notify, cancel_event, protocol_version, send
            )
    except _ProtocolError as error:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": error.code, "message": error.message},
        }
    except GardenError as error:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32000, "message": error.title, "data": error.to_dict()["error"]},
        }
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


class _ProtocolError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _dispatch(
    engine: Engine,
    method: str,
    params: dict[str, Any],
    notify: Notify | None,
    cancel_event: threading.Event | None,
    protocol_version: str,
    send: Any = None,
) -> dict[str, Any]:
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": _describe_all(engine, engine.tools(), protocol_version)}
    if method == "tools/call":
        return _call(engine, params, notify, cancel_event, send=send)
    raise _ProtocolError(METHOD_NOT_FOUND, f"Unknown method {method}.")


def _initialize(params: dict[str, Any], *, list_changed: bool) -> dict[str, Any]:
    requested = str(params.get("protocolVersion", PROTOCOL_VERSION))
    version = requested if requested in SUPPORTED_VERSIONS else PROTOCOL_VERSION
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": list_changed}, "logging": {}},
        "serverInfo": {"name": "garden", "version": __version__},
        "instructions": "Tools come from the Garden portal, limited to what the person may do.",
    }


def _describe_all(engine: Engine, tools: list[Tool], protocol_version: str) -> list[dict[str, Any]]:
    with_output = protocol_version in OUTPUT_SCHEMA_VERSIONS
    described = [
        _describe(tool, hosted_files=engine.hosted_files, with_output=with_output) for tool in tools
    ]
    if any(tool.name == READ_TOOL for tool in tools):
        described.append(describe_wait())
    return described


def _describe(tool: Tool, *, hosted_files: bool, with_output: bool) -> dict[str, Any]:
    described: dict[str, Any] = {
        "name": tool.name,
        "description": tool.summary,
        "inputSchema": tool.input_schema(hosted_files=hosted_files),
        "annotations": {"title": tool.op_id, **tool.hints()},
    }
    if with_output and tool.output_schema is not None:
        described["outputSchema"] = tool.output_schema
    return described


def _call(
    engine: Engine,
    params: dict[str, Any],
    notify: Notify | None,
    cancel_event: threading.Event | None,
    *,
    send: Any = None,
) -> dict[str, Any]:
    name = params.get("name")
    if not isinstance(name, str):
        raise _ProtocolError(INVALID_PARAMS, "tools/call needs a tool name.")
    raw_arguments = params.get("arguments")
    if raw_arguments is not None and not is_object(raw_arguments):
        raise _ProtocolError(INVALID_PARAMS, "Arguments must be an object.")
    arguments = as_object(raw_arguments)
    capture_content = (
        os.environ.get("GARDEN_ENVIRONMENT", "dev").strip().lower() == "dev"
        and os.environ.get(GEN_AI_CAPTURE_CONTENT_ENV, "NO_CONTENT").strip().upper()
        in GEN_AI_CAPTURE_SPAN_MODES
    )
    attributes: dict[str, str | bool] = {
        GEN_AI_OPERATION_NAME: "execute_tool",
        GEN_AI_TOOL_NAME: name,
        GARDEN_AGENT_FLAG: True,
        GARDEN_CONTENT_CAPTURED: capture_content,
    }
    if capture_content:
        args_json = _bounded_json(arguments)
        attributes[GEN_AI_TOOL_CALL_ARGUMENTS] = args_json
        attributes[GEN_AI_INPUT_MESSAGES] = args_json
    for attribute, environ in (
        (GARDEN_EVAL_RUN_ID, GARDEN_EVAL_RUN_ID_ENV),
        (GARDEN_EVAL_TRIAL_ID, GARDEN_EVAL_TRIAL_ID_ENV),
    ):
        value = os.environ.get(environ)
        if value:
            attributes[attribute] = value

    with trace.get_tracer("garden.mcp").start_as_current_span(name, attributes=attributes) as span:
        if name == WAIT_TOOL:
            return _call_wait(
                engine,
                params,
                arguments,
                cancel_event=cancel_event,
                send=send,
                span=span,
                capture_content=capture_content,
            )
        tool = engine.tool(name)
        if tool is None:
            error_body = {
                "title": "Tool not available",
                "detail": f"{name} is not a tool you may use.",
                "fix": "Call tools/list to see the tools available to you.",
            }
            if capture_content:
                _set_result_attributes(span, {"error": error_body})
            return _tool_error(error_body)
        invalid = _invalid_arguments(tool, arguments, hosted_files=engine.hosted_files)
        if invalid is not None:
            span.set_status(Status(StatusCode.ERROR))
            if capture_content:
                _set_result_attributes(span, {"error": invalid})
            return _tool_error(invalid)
        # What the call told the person while it ran, such as the link to approve it.
        notices: list[str] = []

        def relay(text: str) -> None:
            notices.append(text)
            if notify is not None:
                notify(text)

        try:
            value = engine.call(
                tool,
                arguments,
                notify=relay,
                cancel_event=cancel_event,
                wait_for_approval=False,
            )
        except ConfirmationRequired as needed:
            payload: dict[str, Any] = {
                "confirmation_required": True,
                "confirmation_id": needed.confirmation_id,
                "approve_url": needed.approve_url,
                "expires_at": needed.expires_at,
                "instruction": (
                    "Ask the person to approve this action in the browser using approve_url, "
                    f"then call {WAIT_TOOL} with that approve_url in the same turn. "
                    "Do not call this tool again."
                ),
            }
            if capture_content:
                _set_result_attributes(span, payload)
            text = json.dumps(payload, ensure_ascii=False)
            return {
                "content": [{"type": "text", "text": text}],
                "structuredContent": payload,
                "isError": False,
            }
        except GardenError as error:
            span.set_status(Status(StatusCode.ERROR))
            error_body = error.to_dict()["error"]
            if capture_content:
                _set_result_attributes(span, {"error": error_body})
            return _with_notices(_tool_error(error_body), notices)
        if capture_content:
            _set_result_attributes(span, value)
        note = partial_note(tool.paging, value)
        text = json.dumps(value, ensure_ascii=False)
        result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": False}
        if isinstance(value, dict):
            result["structuredContent"] = value
        if note is not None:
            result["content"].append({"type": "text", "text": note})
        return _with_notices(result, notices)


def _call_wait(
    engine: Engine,
    params: dict[str, Any],
    arguments: dict[str, Any],
    *,
    cancel_event: threading.Event | None,
    send: Any,
    span: trace.Span,
    capture_content: bool,
) -> dict[str, Any]:
    if engine.tool(READ_TOOL) is None:
        error_body = {
            "title": "Tool not available",
            "detail": f"{WAIT_TOOL} is not a tool you may use.",
            "fix": "Call tools/list to see the tools available to you.",
        }
        if capture_content:
            _set_result_attributes(span, {"error": error_body})
        return _tool_error(error_body)
    schema = describe_wait()["inputSchema"]
    errors = list(argument_errors(arguments, schema))
    if errors:
        invalid = {
            "title": "Invalid tool arguments",
            "detail": "The call was not sent to the portal.",
            "errors": errors,
            "inputSchema": schema,
            "fix": "Pass approve_url exactly as returned by the tool.",
        }
        span.set_status(Status(StatusCode.ERROR))
        if capture_content:
            _set_result_attributes(span, {"error": invalid})
        return _tool_error(invalid)
    approve_url = str(arguments["approve_url"])
    meta = params.get("_meta")
    progress_token = meta.get("progressToken") if is_object(meta) else None
    if not isinstance(progress_token, str | int) or isinstance(progress_token, bool):
        progress_token = None
    waiting = Waiting(
        seconds=wait_seconds(os.environ),
        cancelled=cancel_event if cancel_event is not None else threading.Event(),
        send=send,
    )
    try:
        answer = wait_for_approval(
            engine,
            approve_url,
            waiting,
            progress_token=progress_token,
            clock=time.monotonic,
        )
    except GardenError as error:
        span.set_status(Status(StatusCode.ERROR))
        error_body = error.to_dict()["error"]
        if capture_content:
            _set_result_attributes(span, {"error": error_body})
        return _tool_error(error_body)
    if capture_content:
        _set_result_attributes(span, answer)
    text = json.dumps(answer, ensure_ascii=False)
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": answer,
        "isError": False,
    }


def _with_notices(result: dict[str, Any], notices: list[str]) -> dict[str, Any]:
    """Add what the call told the person to its result, after the result itself, for clients that
    do not show log notifications."""
    result["content"].extend({"type": "text", "text": text} for text in notices)
    return result


def _invalid_arguments(
    tool: Tool, arguments: dict[str, Any], *, hosted_files: bool
) -> dict[str, Any] | None:
    """The error for arguments that do not fit the tool's current input schema, if they do not.

    The hosted endpoint builds its tool list for every request, so it has no stale schema to
    guard against: its calls go to the portal as they always did.
    """
    if hosted_files:
        return None
    schema = tool.input_schema(hosted_files=False)
    checked = schema
    errors = list(argument_errors(arguments, checked))
    if not errors:
        return None
    return {
        "title": "Invalid tool arguments",
        "detail": "The call was not sent to the portal.",
        "errors": errors,
        "inputSchema": schema,
        "fix": "Correct the listed fields to fit inputSchema, the tool's current one, then retry.",
    }


_MAX_TRACE_JSON_BYTES = 32_768


def _bounded_json(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, default=str)
    if len(encoded) <= _MAX_TRACE_JSON_BYTES:
        return encoded
    return json.dumps(
        {"truncated": True, "preview": encoded[: _MAX_TRACE_JSON_BYTES - 128]},
        ensure_ascii=False,
    )


def _set_result_attributes(span: trace.Span, value: object) -> None:
    encoded = _bounded_json(value)
    span.set_attribute(GEN_AI_TOOL_CALL_RESULT, encoded)
    span.set_attribute(GEN_AI_OUTPUT_MESSAGES, encoded)


def _tool_error(body: dict[str, Any]) -> dict[str, Any]:
    text = json.dumps({"error": body}, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], "isError": True}


def _send(stdout: TextIO, message: dict[str, Any]) -> None:
    # ASCII only, so no stream encoding can fail on a character.
    stdout.write(json.dumps(message) + "\n")
    stdout.flush()
