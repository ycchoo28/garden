"""Hosted MCP behavior through the mounted backend endpoint."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import socket
from collections.abc import AsyncGenerator, AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import FastAPI
from garden.trace_contract import (
    GARDEN_AGENT_LOGIN_ID,
    GARDEN_CONTENT_CAPTURED,
    GARDEN_EVAL_RUN_ID,
    GARDEN_EVAL_RUN_ID_ENV,
    GARDEN_EVAL_TRIAL_ID,
    GARDEN_EVAL_TRIAL_ID_ENV,
    GARDEN_PERSON_ID,
    GEN_AI_OPERATION_NAME,
)
from httpx import AsyncClient, Response
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanContext
from sqlalchemy import select
from uvicorn import Config, Server

import app.core.agent.api as agent_api
from app.config import get_settings
from app.core.agent.models import Confirmation
from app.core.audit.models import AuditEvent
from app.core.users.models import CliLogin, Person, RoleGrant
from app.core.users.service import token_hash
from app.shared.db import session_factory
from tests.critical_calls import critical_calls, grant_every_role
from tests.fakes import FakeIdentity, MovableClock
from tests.result_shapes import validator
from tests.support import bearer, cli_sign_in, sign_in

ENDPOINT = "/api/agent/mcp"
MARCUS = "marcus.lee@fernhill.example"


def _span_attributes(span: Any) -> Mapping[str, Any]:
    attributes: object = span.attributes
    assert isinstance(attributes, Mapping)
    return cast("Mapping[str, Any]", attributes)


def _span_context(span: Any) -> SpanContext:
    context = span.context
    assert context is not None
    return context


@pytest.fixture
def trace_exporter(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)
    yield exporter
    provider.shutdown()


def _loopback_listener() -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    listener.setblocking(False)
    return listener


def _configure_hosted_mcp(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    api_base_url: str,
    **limits: int,
) -> None:
    settings = get_settings().model_copy(
        update={
            "agent_mcp_enabled": True,
            "agent_mcp_api_base_url": api_base_url,
            "agent_mcp_allowed_origins": "https://allowed.example",
            "files_root": tmp_path / "files",
            **limits,
        }
    )
    monkeypatch.setattr(agent_api, "get_settings", lambda: settings)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)


@asynccontextmanager
async def _serving(app: FastAPI, listener: socket.socket) -> AsyncGenerator[str]:
    """Serve the backend on a loopback port, so the hosted Engine can call the same process."""
    server = Server(Config(app, lifespan="off", log_level="critical", access_log=False))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(1000):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started, "The backend loopback API did not start."
        host, port = listener.getsockname()[:2]
        yield f"http://{host}:{port}"
    finally:
        server.should_exit = True
        await task
        listener.close()


@pytest_asyncio.fixture
async def hosted_mcp_server(
    app: FastAPI,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> AsyncIterator[str]:
    """Give the hosted Engine a loopback URL while requests use the mounted public seam."""
    _ = client  # Starting this fixture after client setup ensures the seeded test database exists.
    listener = _loopback_listener()
    host, port = listener.getsockname()[:2]
    _configure_hosted_mcp(app, monkeypatch, tmp_path, api_base_url=f"http://{host}:{port}")
    async with _serving(app, listener) as url:
        yield url


@pytest_asyncio.fixture
async def hosted_mcp_server_without_api_url(
    app: FastAPI,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> AsyncIterator[str]:
    """No API base URL configured: the hosted Engine must call the port the request arrived on."""
    _ = client
    _configure_hosted_mcp(app, monkeypatch, tmp_path, api_base_url="")
    async with _serving(app, _loopback_listener()) as url:
        yield url


@pytest_asyncio.fixture
async def capped_hosted_mcp_server(
    app: FastAPI,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> AsyncIterator[str]:
    """One waiting confirmation per CLI login and two in total."""
    _ = client
    listener = _loopback_listener()
    host, port = listener.getsockname()[:2]
    _configure_hosted_mcp(
        app,
        monkeypatch,
        tmp_path,
        api_base_url=f"http://{host}:{port}",
        agent_mcp_pending_per_login=1,
        agent_mcp_pending_total=2,
    )
    async with _serving(app, listener) as url:
        yield url


@pytest.mark.asyncio
async def test_mounted_mcp_endpoint_uses_real_cli_logins_and_audits_hosted_saves(
    client: AsyncClient,
    identity: FakeIdentity,
    hosted_mcp_server: str,
    clock: MovableClock,
) -> None:
    token = await cli_sign_in(client, identity, MARCUS, device="hosted-agent")
    assert token.startswith("ag_")
    await sign_in(client, identity, MARCUS)
    browser_login = await client.post(
        "/api/agent/my-logins", json={"device": "hosted-agent-web", "expires_in_days": 30}
    )
    assert browser_login.status_code == 201, browser_login.text
    web_token = browser_login.json()["token"]
    assert browser_login.json()["source"] == "web"

    async with session_factory(get_settings().database_url)() as session:
        create_event = await session.scalar(
            select(AuditEvent).where(
                AuditEvent.operation == "agent.my_login.create",
                AuditEvent.target == browser_login.json()["id"],
            )
        )
    assert create_event is not None
    assert "hosted-agent-web" in create_event.summary

    async with AsyncClient(
        base_url=hosted_mcp_server,
        timeout=None,
        headers={"Accept": "application/json, text/event-stream"},
    ) as mcp:
        initialized = await mcp.post(
            ENDPOINT,
            headers=bearer(token),
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            },
        )
        assert initialized.status_code == 200, initialized.text
        assert initialized.json()["result"]["protocolVersion"] == "2025-03-26"

        listing = await mcp.post(
            ENDPOINT,
            headers=bearer(token),
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert listing.status_code == 200, listing.text
        names = {tool["name"] for tool in listing.json()["result"]["tools"]}
        assert {"files_file_read", "files_file_upload", "users_self_read"} <= names
        assert "users_directory_list" not in names
        assert "agent_my_login_create" not in names

        cookie_only = await mcp.post(
            ENDPOINT,
            headers={"Cookie": "garden_session=browser-session"},
            json={"jsonrpc": "2.0", "id": 3, "method": "initialize"},
        )
        assert cookie_only.status_code == 401
        assert cookie_only.headers["www-authenticate"] == "Bearer"
        bad_token = await mcp.post(
            ENDPOINT,
            headers={"Authorization": "Bearer ag_invalid"},
            json={"jsonrpc": "2.0", "id": 4, "method": "initialize"},
        )
        assert bad_token.status_code == 401
        refused_origin = await mcp.post(
            ENDPOINT,
            headers={**bearer(token), "Origin": "https://attacker.example"},
            json={"jsonrpc": "2.0", "id": 5, "method": "initialize"},
        )
        assert refused_origin.status_code == 403
        accepted_origin = await mcp.post(
            ENDPOINT,
            headers={**bearer(token), "Origin": "https://allowed.example"},
            json={"jsonrpc": "2.0", "id": 6, "method": "initialize"},
        )
        assert accepted_origin.status_code == 200

        content = b"hosted upload bytes"
        uploaded = await mcp.post(
            ENDPOINT,
            headers=bearer(web_token),
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "files_file_upload",
                    "arguments": {
                        "path": {
                            "filename": "agent.txt",
                            "content_type": "text/plain",
                            "data_base64": base64.b64encode(content).decode("ascii"),
                        }
                    },
                },
            },
        )
        assert uploaded.status_code == 200, uploaded.text
        result = uploaded.json()["result"]
        assert result["isError"] is False
        file_reply = json.loads(result["content"][0]["text"])
        assert file_reply["size_bytes"] == len(content)
        assert file_reply["sha256"] == hashlib.sha256(content).hexdigest()

        async with session_factory(get_settings().database_url)() as session:
            person = await session.scalar(select(Person).where(Person.email == MARCUS))
            event = await session.scalar(
                select(AuditEvent).where(
                    AuditEvent.operation == "files.file.upload",
                    AuditEvent.target == f"file:{file_reply['sha256']}",
                )
            )
            if person is not None:
                session.add(RoleGrant(person_id=person.id, role="manager"))
                await session.commit()
            else:
                pytest.fail("The seeded person is missing.")
        assert event is not None
        assert event.acting_as_agent is True
        assert event.device == "hosted-agent-web"
        assert event.login_created_at is not None
        assert "Agent login source: web" in event.summary

        refreshed = await mcp.post(
            ENDPOINT,
            headers=bearer(token),
            json={"jsonrpc": "2.0", "id": 8, "method": "tools/list"},
        )
        refreshed_names = {tool["name"] for tool in refreshed.json()["result"]["tools"]}
        assert "users_directory_list" in refreshed_names

        refused_create = await mcp.post(
            "/api/agent/my-logins",
            headers=bearer(token),
            json={"device": "agent-made", "expires_in_days": 90},
        )
        assert refused_create.status_code == 403

        clock.advance(timedelta(days=30))
        expired = await mcp.post(
            ENDPOINT,
            headers=bearer(web_token),
            json={"jsonrpc": "2.0", "id": 9, "method": "tools/list"},
        )
        assert expired.status_code == 401
        assert expired.headers["www-authenticate"] == "Bearer"
        clock.advance(-timedelta(days=30))
        revoked = await client.post(f"/api/agent/my-logins/{browser_login.json()['id']}/sign-out")
        assert revoked.status_code == 204
        no_longer_valid = await mcp.post(
            ENDPOINT,
            headers=bearer(web_token),
            json={"jsonrpc": "2.0", "id": 10, "method": "tools/list"},
        )
        assert no_longer_valid.status_code == 401

        default_expiry = await client.post("/api/agent/my-logins", json={"device": "default"})
        long_expiry = await client.post(
            "/api/agent/my-logins", json={"device": "long", "expires_in_days": 365}
        )
        never_expires = await client.post(
            "/api/agent/my-logins", json={"device": "no-expiry", "expires_in_days": None}
        )
        assert (
            default_expiry.status_code
            == long_expiry.status_code
            == never_expires.status_code
            == 201
        )
        default_date = datetime.fromisoformat(default_expiry.json()["expires_at"])
        assert default_date == clock.now() + timedelta(days=90)
        long_date = datetime.fromisoformat(long_expiry.json()["expires_at"])
        assert long_date == clock.now() + timedelta(days=365)
        assert never_expires.json()["expires_at"] is None

        listed_logins = await client.get("/api/agent/my-logins")
        listed = {row["id"]: row for row in listed_logins.json()}
        assert listed[browser_login.json()["id"]]["source"] == "web"
        assert "token" not in listed[browser_login.json()["id"]]

        async with session_factory(get_settings().database_url)() as session:
            row = await session.get(CliLogin, browser_login.json()["id"])
        assert row is not None
        assert row.token_hash == token_hash(web_token)
        assert row.token_hash != web_token
        assert row.expires_at is not None


@pytest.mark.asyncio
async def test_critical_mcp_calls_stream_confirmation_and_disconnect_cancels(
    client: AsyncClient,
    identity: FakeIdentity,
    hosted_mcp_server: str,
    clock: MovableClock,
) -> None:
    clock.current = datetime.now(UTC)
    token = await cli_sign_in(client, identity, MARCUS, device="confirmation-agent")
    await sign_in(client, identity, MARCUS)
    async with AsyncClient(
        base_url=hosted_mcp_server,
        timeout=None,
        headers={"Accept": "application/json, text/event-stream"},
    ) as mcp:
        uploaded = await mcp.post(
            ENDPOINT,
            headers=bearer(token),
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "files_file_upload",
                    "arguments": {
                        "path": {
                            "filename": "confirm.txt",
                            "content_type": "text/plain",
                            "data_base64": base64.b64encode(b"confirm me").decode("ascii"),
                        }
                    },
                },
            },
        )
        sha256 = json.loads(uploaded.json()["result"]["content"][0]["text"])["sha256"]

        first = await mcp.post(
            ENDPOINT,
            headers=bearer(token),
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "files_file_delete",
                    "arguments": {"sha256": sha256},
                },
            },
        )
        assert first.status_code == 200
        first_body = json.loads(first.json()["result"]["content"][0]["text"])
        assert first_body["confirmation_required"] is True
        confirmation_id = first_body["confirmation_id"]
        approve_url = first_body["approve_url"]

        async with mcp.stream(
            "POST",
            ENDPOINT,
            headers=bearer(token),
            json={
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {
                    "name": "agent_confirmation_wait",
                    "arguments": {"approve_url": approve_url},
                    "_meta": {"progressToken": 1},
                },
            },
        ) as response:
            assert response.status_code == 200
            lines = response.aiter_lines().__aiter__()
            events = await _read_sse_messages(lines, 1)
            assert events[0]["method"] == "notifications/progress"
            assert confirmation_id in events[0]["params"]["message"]
            decided = await client.post(
                f"/api/agent/my-confirmations/{confirmation_id}/decision",
                json={"decision": "approve"},
            )
            assert decided.status_code == 200, decided.text
            result = await _read_sse_messages(lines, 1)
            assert result[0]["id"] == 20
            assert result[0]["result"]["isError"] is False, result[0]

        uploaded_again = await mcp.post(
            ENDPOINT,
            headers=bearer(token),
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "files_file_upload",
                    "arguments": {
                        "path": {
                            "filename": "disconnect.txt",
                            "content_type": "text/plain",
                            "data_base64": base64.b64encode(b"keep me").decode("ascii"),
                        }
                    },
                },
            },
        )
        disconnect_sha = json.loads(uploaded_again.json()["result"]["content"][0]["text"])["sha256"]
        second = await mcp.post(
            ENDPOINT,
            headers=bearer(token),
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "files_file_delete",
                    "arguments": {"sha256": disconnect_sha},
                },
            },
        )
        assert second.status_code == 200
        second_body = json.loads(second.json()["result"]["content"][0]["text"])
        confirmation_id = second_body["confirmation_id"]
        approve_url = second_body["approve_url"]
        async with mcp.stream(
            "POST",
            ENDPOINT,
            headers=bearer(token),
            json={
                "jsonrpc": "2.0",
                "id": 40,
                "method": "tools/call",
                "params": {
                    "name": "agent_confirmation_wait",
                    "arguments": {"approve_url": approve_url},
                    "_meta": {"progressToken": 2},
                },
            },
        ) as response:
            assert response.status_code == 200
            lines = response.aiter_lines().__aiter__()
            messages = await _read_sse_messages(lines, 1)
            assert messages[0]["method"] == "notifications/progress"

        # Disconnecting the wait does not cancel the confirmation itself (ADR 0037).
        decided = await client.post(
            f"/api/agent/my-confirmations/{confirmation_id}/decision",
            json={"decision": "approve"},
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["status"] == "used"
        confirmation = await client.get(
            f"/api/agent/my-confirmations/{confirmation_id}", headers=bearer(token)
        )
        assert confirmation.status_code == 200
        assert confirmation.json()["status"] == "used"


@pytest.mark.asyncio
async def test_rejected_and_expired_confirmations_do_not_run_hosted_actions(
    client: AsyncClient,
    identity: FakeIdentity,
    hosted_mcp_server: str,
    clock: MovableClock,
) -> None:
    clock.current = datetime.now(UTC)
    token = await cli_sign_in(client, identity, MARCUS, device="confirmation-outcomes")
    await sign_in(client, identity, MARCUS)

    async with AsyncClient(
        base_url=hosted_mcp_server,
        timeout=None,
        headers={"Accept": "application/json, text/event-stream"},
    ) as mcp:

        async def upload(filename: str) -> str:
            result = await mcp.post(
                ENDPOINT,
                headers=bearer(token),
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "files_file_upload",
                        "arguments": {
                            "path": {
                                "filename": filename,
                                "content_type": "text/plain",
                                "data_base64": base64.b64encode(filename.encode()).decode("ascii"),
                            }
                        },
                    },
                },
            )
            assert result.status_code == 200, result.text
            return json.loads(result.json()["result"]["content"][0]["text"])["sha256"]

        async def delete(sha256: str, decision: str | None) -> dict[str, Any]:
            asked = await mcp.post(
                ENDPOINT,
                headers=bearer(token),
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "files_file_delete",
                        "arguments": {"sha256": sha256},
                    },
                },
            )
            assert asked.status_code == 200
            asked_body = json.loads(asked.json()["result"]["content"][0]["text"])
            confirmation_id = asked_body["confirmation_id"]
            approve_url = asked_body["approve_url"]
            async with mcp.stream(
                "POST",
                ENDPOINT,
                headers=bearer(token),
                json={
                    "jsonrpc": "2.0",
                    "id": 20,
                    "method": "tools/call",
                    "params": {
                        "name": "agent_confirmation_wait",
                        "arguments": {"approve_url": approve_url},
                        "_meta": {"progressToken": 1},
                    },
                },
            ) as response:
                assert response.status_code == 200
                lines = response.aiter_lines().__aiter__()
                _ = await _read_sse_messages(lines, 1)
                if decision is not None:
                    decided = await client.post(
                        f"/api/agent/my-confirmations/{confirmation_id}/decision",
                        json={"decision": decision},
                    )
                    assert decided.status_code == 200, decided.text
                else:
                    clock.advance(timedelta(minutes=11))
                return (await _read_sse_messages(lines, 1))[0]

        rejected_sha = await upload("reject.txt")
        rejected = await delete(rejected_sha, "reject")
        assert rejected["result"]["isError"] is True
        assert "rejected" in rejected["result"]["content"][0]["text"].lower()

        expired_sha = await upload("expire.txt")
        expired = await delete(expired_sha, None)
        assert expired["result"]["isError"] is True
        assert "expired" in expired["result"]["content"][0]["text"].lower()

        for request_id, sha256 in enumerate((rejected_sha, expired_sha), start=3):
            read = await mcp.post(
                ENDPOINT,
                headers=bearer(token),
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/call",
                    "params": {
                        "name": "files_file_read",
                        "arguments": {"sha256": sha256},
                    },
                },
            )
            assert read.json()["result"]["isError"] is False


async def _read_sse_messages(lines: AsyncIterator[str], count: int) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    while len(messages) < count:
        line = await anext(lines)
        if line.startswith("data: "):
            messages.append(json.loads(line.removeprefix("data: ")))
    return messages


def _last_sse_message(response: Response) -> dict[str, Any]:
    """The final JSON-RPC message of a call that streamed its confirmation wait."""
    messages = [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    return messages[-1]


def _call(request_id: int, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


async def _pending_confirmation_ids() -> list[UUID]:
    async with session_factory(get_settings().database_url)() as session:
        rows = await session.scalars(
            select(Confirmation.id).where(Confirmation.decided_at.is_(None))
        )
        return list(rows)


async def _until_pending(count: int) -> None:
    for _ in range(500):
        if len(await _pending_confirmation_ids()) >= count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"Fewer than {count} confirmations ever waited.")


@pytest.mark.asyncio
async def test_invalid_critical_calls_fail_at_once_and_ask_for_no_approval(
    app: FastAPI,
    client: AsyncClient,
    identity: FakeIdentity,
    hosted_mcp_server: str,
) -> None:
    await grant_every_role(app, MARCUS)
    token = await cli_sign_in(client, identity, MARCUS, device="invalid-calls")
    async with AsyncClient(
        base_url=hosted_mcp_server,
        timeout=30,
        headers={"Accept": "application/json, text/event-stream"},
    ) as mcp:
        for operation, (_, bad) in critical_calls(app, by_agent=True).items():
            for call in bad:
                if call.arguments is None:
                    continue
                response = await mcp.post(
                    ENDPOINT,
                    headers=bearer(token),
                    json=_call(1, operation.replace(".", "_"), call.arguments),
                )
                case = f"{operation}, {call.label}: {response.text}"
                # A call that waits for approval would answer as an event stream, not as JSON.
                result = response.json()["result"]
                assert result["isError"] is True, case
                assert "422" in result["content"][0]["text"], case
        async with session_factory(get_settings().database_url)() as session:
            assert list(await session.scalars(select(Confirmation.id))) == []


@pytest.mark.asyncio
async def test_without_a_configured_api_url_the_engine_calls_the_port_it_arrived_on(
    client: AsyncClient,
    identity: FakeIdentity,
    hosted_mcp_server_without_api_url: str,
) -> None:
    token = await cli_sign_in(client, identity, MARCUS, device="derived-url")
    async with AsyncClient(
        base_url=hosted_mcp_server_without_api_url,
        timeout=None,
        headers={"Accept": "application/json, text/event-stream"},
    ) as mcp:
        listing = await mcp.post(
            ENDPOINT,
            headers=bearer(token),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert listing.status_code == 200, listing.text
        assert "users_self_read" in {tool["name"] for tool in listing.json()["result"]["tools"]}

        me = await mcp.post(
            ENDPOINT,
            headers=bearer(token),
            json=_call(2, "users_self_read", {}),
        )
        assert me.status_code == 200, me.text
        assert me.json()["result"]["isError"] is False
        assert MARCUS in me.json()["result"]["content"][0]["text"]


@pytest.mark.asyncio
async def test_confirmation_waits_are_capped_per_login_and_in_total(
    client: AsyncClient,
    identity: FakeIdentity,
    capped_hosted_mcp_server: str,
    clock: MovableClock,
) -> None:
    # One wait per CLI login and two in total: a second login may wait, a third may not.
    clock.current = datetime.now(UTC)
    first = await cli_sign_in(client, identity, MARCUS, device="cap-first")
    second = await cli_sign_in(client, identity, MARCUS, device="cap-second")
    third = await cli_sign_in(client, identity, MARCUS, device="cap-third")
    await sign_in(client, identity, MARCUS)
    async with AsyncClient(
        base_url=capped_hosted_mcp_server,
        timeout=None,
        headers={"Accept": "application/json, text/event-stream"},
    ) as mcp:
        uploads: list[str] = []
        for token, name in ((first, "cap-first.txt"), (second, "cap-second.txt")):
            uploaded = await mcp.post(
                ENDPOINT,
                headers=bearer(token),
                json=_call(
                    1,
                    "files_file_upload",
                    {
                        "path": {
                            "filename": name,
                            "content_type": "text/plain",
                            "data_base64": base64.b64encode(name.encode()).decode("ascii"),
                        }
                    },
                ),
            )
            assert uploaded.status_code == 200, uploaded.text
            uploads.append(json.loads(uploaded.json()["result"]["content"][0]["text"])["sha256"])
        first_sha, second_sha = uploads

        first_asked = await mcp.post(
            ENDPOINT,
            headers=bearer(first),
            json=_call(2, "files_file_delete", {"sha256": first_sha}),
        )
        first_url = json.loads(first_asked.json()["result"]["content"][0]["text"])["approve_url"]
        second_asked = await mcp.post(
            ENDPOINT,
            headers=bearer(second),
            json=_call(4, "files_file_delete", {"sha256": second_sha}),
        )
        second_url = json.loads(second_asked.json()["result"]["content"][0]["text"])["approve_url"]
        await _until_pending(2)

        waiting_first = asyncio.create_task(
            mcp.post(
                ENDPOINT,
                headers=bearer(first),
                json=_call(20, "agent_confirmation_wait", {"approve_url": first_url}),
            )
        )
        await asyncio.sleep(0.1)
        same_login = await mcp.post(
            ENDPOINT,
            headers=bearer(first),
            json=_call(3, "agent_confirmation_wait", {"approve_url": first_url}),
        )
        assert "too many confirmations" in same_login.json()["error"]["message"].lower()

        waiting_second = asyncio.create_task(
            mcp.post(
                ENDPOINT,
                headers=bearer(second),
                json=_call(40, "agent_confirmation_wait", {"approve_url": second_url}),
            )
        )
        await asyncio.sleep(0.1)
        over_total = await mcp.post(
            ENDPOINT,
            headers=bearer(third),
            json=_call(5, "agent_confirmation_wait", {"approve_url": first_url}),
        )
        assert "too many confirmations" in over_total.json()["error"]["message"].lower()
        assert len(await _pending_confirmation_ids()) == 2

        for confirmation_id in await _pending_confirmation_ids():
            decided = await client.post(
                f"/api/agent/my-confirmations/{confirmation_id}/decision",
                json={"decision": "approve"},
            )
            assert decided.status_code == 200, decided.text
        for waiting in (waiting_first, waiting_second):
            completed = await asyncio.wait_for(waiting, timeout=10)
            assert completed.status_code == 200, completed.text
            reply = completed.json()
            assert reply["id"] in {20, 40}
            assert reply["result"]["isError"] is False, reply
        assert len(await _pending_confirmation_ids()) == 0


@pytest.mark.asyncio
async def test_path_like_upload_arguments_are_refused_through_the_mounted_endpoint(
    client: AsyncClient,
    identity: FakeIdentity,
    hosted_mcp_server: str,
    tmp_path: Path,
) -> None:
    token = await cli_sign_in(client, identity, MARCUS, device="path-refusal")
    secret = tmp_path / "secret.txt"
    secret.write_text("this file must never be uploaded", encoding="utf-8")
    encoded = base64.b64encode(b"content").decode("ascii")
    refused_values: list[Any] = [
        str(secret),
        "/etc/passwd",
        {"filename": "nested/secret.txt", "content_type": "text/plain", "data_base64": encoded},
        {"filename": "../secret.txt", "content_type": "text/plain", "data_base64": encoded},
    ]
    async with AsyncClient(
        base_url=hosted_mcp_server,
        timeout=None,
        headers={"Accept": "application/json, text/event-stream"},
    ) as mcp:
        for request_id, value in enumerate(refused_values, start=1):
            response = await mcp.post(
                ENDPOINT,
                headers=bearer(token),
                json=_call(request_id, "files_file_upload", {"path": value}),
            )
            assert response.status_code == 200, response.text
            result = response.json()["result"]
            assert result["isError"] is True, result
            error = json.loads(result["content"][0]["text"])["error"]
            assert error["title"] in {"Invalid hosted file", "Invalid hosted filename"}

    stored_root = tmp_path / "files"
    stored = (
        [path for path in stored_root.rglob("*") if path.is_file()] if stored_root.exists() else []
    )
    assert stored == []


@pytest.mark.asyncio
async def test_api_and_hosted_mcp_spans_continue_traceparent_and_share_identity(
    client: AsyncClient,
    identity: FakeIdentity,
    hosted_mcp_server: str,
    trace_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(GARDEN_EVAL_RUN_ID_ENV, "run-14")
    monkeypatch.setenv(GARDEN_EVAL_TRIAL_ID_ENV, "trial-14")
    token = await cli_sign_in(client, identity, MARCUS, device="trace-test")
    async with session_factory(get_settings().database_url)() as session:
        login = await session.scalar(
            select(CliLogin).where(CliLogin.token_hash == token_hash(token))
        )
    assert login is not None

    api_trace_id = secrets.token_hex(16)
    api_parent_id = secrets.token_hex(8)
    response = await client.get(
        "/api/users/me",
        headers={
            **bearer(token),
            "traceparent": f"00-{api_trace_id}-{api_parent_id}-01",
        },
    )
    assert response.status_code == 200, response.text
    person_id = response.json()["id"]
    assert response.headers["x-garden-agent-login-id"] == str(login.id)
    assert response.headers["x-garden-person-id"] == person_id

    async with AsyncClient(
        base_url=hosted_mcp_server,
        timeout=None,
        headers={"Accept": "application/json, text/event-stream"},
    ) as mcp:
        hosted_trace_id = secrets.token_hex(16)
        hosted_parent_id = secrets.token_hex(8)
        tool_call = await mcp.post(
            ENDPOINT,
            headers={
                **bearer(token),
                "traceparent": f"00-{hosted_trace_id}-{hosted_parent_id}-01",
            },
            json=_call(1, "users_self_read", {}),
        )
    assert tool_call.status_code == 200, tool_call.text
    assert tool_call.json()["result"]["isError"] is False

    spans = trace_exporter.get_finished_spans()
    for _ in range(100):
        if any(span.name == "agent.mcp" for span in spans):
            break
        await asyncio.sleep(0.01)
        spans = trace_exporter.get_finished_spans()
    api_span = next(
        span
        for span in spans
        if span.name == "users.self.read" and _span_context(span).trace_id == int(api_trace_id, 16)
    )
    api_attributes = _span_attributes(api_span)
    assert api_span.parent is not None
    assert api_span.parent.span_id == int(api_parent_id, 16)
    assert api_attributes["garden.agent.flag"] is True
    assert api_attributes[GARDEN_AGENT_LOGIN_ID] == str(login.id)
    assert api_attributes[GARDEN_PERSON_ID] == person_id
    assert api_attributes[GARDEN_EVAL_RUN_ID] == "run-14"
    assert api_attributes[GARDEN_EVAL_TRIAL_ID] == "trial-14"
    assert api_attributes[GARDEN_CONTENT_CAPTURED] is False

    hosted_trace_spans = [
        span for span in spans if _span_context(span).trace_id == int(hosted_trace_id, 16)
    ]
    assert hosted_trace_spans, [
        (
            span.name,
            f"{_span_context(span).trace_id:032x}",
            span.parent.span_id if span.parent else None,
        )
        for span in spans
    ]
    hosted_span = next((span for span in hosted_trace_spans if span.name == "agent.mcp"), None)
    assert hosted_span is not None, [
        (
            span.name,
            f"{_span_context(span).span_id:016x}",
            f"{span.parent.span_id:016x}" if span.parent else None,
        )
        for span in hosted_trace_spans
    ]
    tool_span = next(span for span in hosted_trace_spans if span.name == "users_self_read")
    route_span = next(
        span
        for span in hosted_trace_spans
        if span.name == "users.self.read"
        and span.parent is not None
        and span.parent.span_id == _span_context(tool_span).span_id
    )
    assert hosted_span.parent is not None
    assert hosted_span.parent.span_id == int(hosted_parent_id, 16)
    assert tool_span.parent is not None
    assert tool_span.parent.span_id == _span_context(hosted_span).span_id
    assert route_span.parent is not None
    assert route_span.parent.span_id == _span_context(tool_span).span_id
    hosted_attributes = _span_attributes(hosted_span)
    tool_attributes = _span_attributes(tool_span)
    route_attributes = _span_attributes(route_span)
    assert hosted_attributes["garden.agent.flag"] is True, [
        (
            span.name,
            f"{_span_context(span).span_id:016x}",
            f"{span.parent.span_id:016x}" if span.parent else None,
            dict(_span_attributes(span)),
        )
        for span in hosted_trace_spans
    ]
    assert hosted_attributes[GARDEN_AGENT_LOGIN_ID] == str(login.id)
    assert hosted_attributes[GARDEN_PERSON_ID] == person_id
    assert hosted_attributes[GARDEN_EVAL_TRIAL_ID] == "trial-14"
    assert tool_attributes[GEN_AI_OPERATION_NAME] == "execute_tool"
    assert tool_attributes["garden.agent.flag"] is True
    assert tool_attributes[GARDEN_AGENT_LOGIN_ID] == str(login.id)
    assert tool_attributes[GARDEN_PERSON_ID] == person_id
    assert tool_attributes[GARDEN_EVAL_TRIAL_ID] == "trial-14"
    assert route_attributes[GEN_AI_OPERATION_NAME] == "execute_tool"
    assert route_attributes[GARDEN_AGENT_LOGIN_ID] == str(login.id)


@pytest.mark.asyncio
async def test_real_results_conform_to_the_output_schemas_the_endpoint_advertises(
    client: AsyncClient, identity: FakeIdentity, hosted_mcp_server: str
) -> None:
    admin = "dev.admin@fernhill.example"
    await sign_in(client, identity, admin)
    created = await client.post(
        "/api/knowledge/collections", json={"name": "Policies", "rules": []}
    )
    assert created.status_code == 201, created.text
    token = await cli_sign_in(client, identity, admin, device="shapes-agent")
    calls: dict[str, dict[str, str]] = {
        "users_self_read": {},
        "knowledge_status_read": {},
        "knowledge_collection_read": {"collection_id": created.json()["id"]},
        "audit_event_list": {},
    }
    async with AsyncClient(
        base_url=hosted_mcp_server,
        headers={"Accept": "application/json, text/event-stream", **bearer(token)},
    ) as mcp:

        async def rpc(method: str, params: dict[str, Any], version: str | None) -> Any:
            reply = await mcp.post(
                ENDPOINT,
                headers={"MCP-Protocol-Version": version} if version else {},
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            )
            assert reply.status_code == 200, reply.text
            return reply.json()["result"]

        listed = await rpc("tools/list", {}, "2025-06-18")
        schemas = {tool["name"]: tool.get("outputSchema") for tool in listed["tools"]}
        # A list and a download have no object to describe.
        assert schemas["users_directory_list"] is None
        assert schemas["files_file_read"] is None
        for name, arguments in calls.items():
            validator(schemas[name]).check_schema(schemas[name])
            result = await rpc("tools/call", {"name": name, "arguments": arguments}, "2025-06-18")
            assert result["isError"] is False, result
            validator(schemas[name]).validate(result["structuredContent"])
        for older in ("2025-03-26", None):
            listed = await rpc("tools/list", {}, older)
            assert not [tool["name"] for tool in listed["tools"] if "outputSchema" in tool]
