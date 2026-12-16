"""A critical call waits for the person's approval in the browser (ADR 0012).

The MCP cases run `garden mcp` as a subprocess, as an agent's client does. The fake portal answers
each confirmation as the test chose, after the command has polled a few times, as if the person had
answered in the browser while the command waited.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from garden.engine import Engine, PortalClient
from garden.shared import GardenError
from tests.shared.fake_portal import GOOD_TOKEN, FakePortal
from tests.shared.garden_cli import run_garden, store_token

SHA = "ab" * 32


CONFIRMATION_READ_PATH = {
    "/api/agent/my-confirmations/{confirmation_id}": {
        "get": {
            "operationId": "agent.confirmation.read",
            "description": "Check whether the person has approved a confirmation.",
            "x-agent": {"confirm": False, "tool": True, "save": False},
            "x-permission": "files.view",
            "parameters": [
                {
                    "name": "confirmation_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
        }
    }
}


def _delete_and_wait_messages(portal_url: str) -> list[dict[str, Any]]:
    return [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "files_file_delete", "arguments": {"sha256": SHA}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "agent_confirmation_wait",
                "arguments": {"approve_url": f"{portal_url}/agent/confirmations/conf-1"},
            },
        },
    ]


def _run_mcp(env: dict[str, str], portal_url: str) -> tuple[list[dict[str, Any]], str]:
    stdin = "".join(json.dumps(message) + "\n" for message in _delete_and_wait_messages(portal_url))
    result = run_garden(env, "mcp", stdin=stdin)
    assert result.returncode == 0, result.stderr
    messages = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    return messages, result.stderr


def _reply(messages: list[dict[str, Any]], request_id: int = 2) -> dict[str, Any]:
    for message in messages:
        if message.get("id") == request_id:
            result: dict[str, Any] = message["result"]
            return result
    raise AssertionError(f"no reply to request {request_id}")


def _error_title(result: dict[str, Any]) -> str:
    body = json.loads(result["content"][0]["text"])
    title: str = body["error"]["title"]
    return title


def test_a_critical_call_returns_approve_url_and_wait_returns_the_stored_result(
    portal: FakePortal, env: dict[str, str]
) -> None:
    store_token(env, portal.url, GOOD_TOKEN)
    portal.extra_paths = CONFIRMATION_READ_PATH
    portal.auto_decision = "approved"
    portal.polls_before_decision = 2

    messages, _ = _run_mcp(env, portal.url)

    first = _reply(messages, 2)
    assert first["isError"] is False
    first_body = json.loads(first["content"][0]["text"])
    assert first_body["confirmation_required"] is True
    assert first_body["confirmation_id"] == "conf-1"
    assert first_body["approve_url"] == f"{portal.url}/agent/confirmations/conf-1"

    waited = _reply(messages, 3)
    assert waited["isError"] is False
    waited_body = json.loads(waited["content"][0]["text"])
    assert waited_body["approval"] == "approved"
    assert waited_body["ran"] is True
    assert waited_body["confirmation_id"] == "conf-1"
    assert portal.deleted == [SHA]
    # No retry with X-Garden-Confirmation: approval ran the stored request.
    assert portal.retries == []


def test_a_rejected_call_does_not_run_and_says_so(portal: FakePortal, env: dict[str, str]) -> None:
    store_token(env, portal.url, GOOD_TOKEN)
    portal.extra_paths = CONFIRMATION_READ_PATH
    portal.auto_decision = "rejected"

    messages, _ = _run_mcp(env, portal.url)

    result = _reply(messages, 3)
    assert result["isError"] is True
    assert _error_title(result) == "The person rejected this action"
    assert portal.deleted == []


def test_an_approval_that_runs_out_does_not_run(portal: FakePortal, env: dict[str, str]) -> None:
    store_token(env, portal.url, GOOD_TOKEN)
    portal.extra_paths = CONFIRMATION_READ_PATH
    # The portal has closed the confirmation, so nobody can approve it any more.
    portal.auto_decision = "expired"

    messages, _ = _run_mcp(env, portal.url)

    result = _reply(messages, 3)
    assert result["isError"] is True
    assert _error_title(result) == "The approval expired"
    assert portal.deleted == []


def test_the_engine_polls_until_the_answer_and_then_runs_the_call(
    portal: FakePortal, tmp_path: Path
) -> None:
    portal.auto_decision = "approved"
    portal.polls_before_decision = 2
    naps: list[float] = []
    notices: list[str] = []
    engine = Engine(
        PortalClient(portal.url, token=GOOD_TOKEN),
        tmp_path,
        sleep=naps.append,
        poll_seconds=0.5,
    )
    tool = engine.tool("files_file_delete")
    assert tool is not None

    engine.call(tool, {"sha256": SHA}, notify=notices.append)

    # Two polls found it still pending, the third found it approved, and the call then ran.
    assert naps == [0.5, 0.5]
    assert len(notices) == 1
    assert f"{portal.url}/agent/confirmations/conf-1" in notices[0]
    assert portal.deleted == [SHA]


def test_naive_confirmation_expiry_is_treated_as_utc(portal: FakePortal, tmp_path: Path) -> None:
    previous_timezone = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Kuala_Lumpur"
    time.tzset()
    try:
        portal.auto_decision = "approved"
        portal.naive_confirmation_expiry = True
        engine = Engine(PortalClient(portal.url, token=GOOD_TOKEN), tmp_path, sleep=lambda _: None)
        tool = engine.tool("files_file_delete")
        assert tool is not None

        engine.call(tool, {"sha256": SHA})
        assert portal.deleted == [SHA]
    finally:
        if previous_timezone is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous_timezone
        time.tzset()


def test_the_default_poll_sees_an_approval_within_a_second(
    portal: FakePortal, tmp_path: Path
) -> None:
    """A person who approves waits for the command to go on, so the default poll stays short."""
    portal.auto_decision = "approved"
    portal.polls_before_decision = 2
    naps: list[float] = []
    engine = Engine(PortalClient(portal.url, token=GOOD_TOKEN), tmp_path, sleep=naps.append)
    tool = engine.tool("files_file_delete")
    assert tool is not None

    engine.call(tool, {"sha256": SHA})

    assert naps == [1.0, 1.0]
    assert portal.deleted == [SHA]


def test_the_engine_stops_waiting_when_the_time_runs_out_on_its_own_clock(
    portal: FakePortal, tmp_path: Path
) -> None:
    # Nobody answers. The command's clock is an hour on, past the confirmation's ten minutes.
    later = time.time() + 3600
    naps: list[float] = []
    engine = Engine(
        PortalClient(portal.url, token=GOOD_TOKEN),
        tmp_path,
        sleep=naps.append,
        clock=lambda: later,
    )
    tool = engine.tool("files_file_delete")
    assert tool is not None

    with pytest.raises(GardenError) as expired:
        engine.call(tool, {"sha256": SHA})

    assert expired.value.title == "The approval expired"
    assert naps == []
    assert portal.deleted == []
