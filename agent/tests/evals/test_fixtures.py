"""Fixtures act on the trial world as people with browser sessions."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.evals.fixtures import EVAL_CLOCK_PATH, FixtureContext, FixtureError
from tests.shared.paths import REPO

LENA = "lena.fischer@fernhill.example"

CONTRACT: dict[str, object] = {
    "paths": {
        "/api/things/{thing_id}/notes": {
            "post": {
                "operationId": "things.note.add",
                "parameters": [{"name": "thing_id", "in": "path"}],
                "requestBody": {"content": {"application/json": {}}},
            }
        },
        "/api/things": {
            "get": {
                "operationId": "things.thing.list",
                "parameters": [{"name": "month", "in": "query"}],
            }
        },
        "/api/agent/my-confirmations/{confirmation_id}/decision": {
            "post": {
                "operationId": "agent.confirmation.decide",
                "parameters": [{"name": "confirmation_id", "in": "path"}],
                "requestBody": {"content": {"application/json": {}}},
            }
        },
        "/api/files": {
            "post": {
                "operationId": "files.file.upload",
                "requestBody": {
                    "content": {
                        "multipart/form-data": {"schema": {"$ref": "#/components/schemas/Upload"}}
                    }
                },
            }
        },
    },
    "components": {
        "schemas": {"Upload": {"properties": {"file": {"contentMediaType": "application/pdf"}}}}
    },
}


class Portal(ThreadingHTTPServer):
    """A portal and its identity provider on one port, recording what fixtures send."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.signed_in: list[str] = []
        self.calls: list[tuple[str, str, str | None, bytes]] = []


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def _reply(self, status: int, body: object = None, **headers: str) -> None:
        content = json.dumps(body).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:
        portal = self.server
        assert isinstance(portal, Portal)
        path = urlsplit(self.path).path
        if path == "/auth/login":
            self._reply(302, Location=f"{portal.url}/authorize?state=one")
        elif path == "/auth/callback":
            subject = parse_qs(urlsplit(self.path).query)["code"][0]
            self._reply(302, Location="/", Set_Cookie=f"garden_session=session-{subject}; Path=/")
        elif path == "/api/openapi.json":
            self._reply(200, CONTRACT)
        else:
            portal.calls.append(("GET", self.path, self.headers["Cookie"], b""))
            self._reply(200, [])

    def do_POST(self) -> None:
        portal = self.server
        assert isinstance(portal, Portal)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if urlsplit(self.path).path == "/authorize":
            subject = parse_qs(body.decode())["username"][0]
            portal.signed_in.append(subject)
            # The public address differs from the API's, as it does in a trial.
            self._reply(302, Location=f"http://portal.test/auth/callback?code={subject}&state=one")
            return
        portal.calls.append(("POST", self.path, self.headers["Cookie"], body))
        if self.path == EVAL_CLOCK_PATH:
            self._reply(200, {"now": "2027-03-01T00:00:00Z"})
        elif self.path.endswith("/refused/notes"):
            self._reply(409, {"detail": "The version moved on."})
        elif self.path.endswith("/guarded/notes"):
            self._reply(428, {"confirmation_id": "c-1"})
        else:
            self._reply(201, {"ok": True})


@pytest.fixture
def portal() -> Iterator[Portal]:
    server = Portal()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def test_a_person_signs_in_once_and_calls_operations_by_id(portal: Portal, tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.pdf"
    receipt.write_bytes(b"%PDF receipt")
    context = FixtureContext(portal.url, tmp_path)
    lena = context.as_person(LENA)

    added = lena.call("things.note.add", {"thing_id": "a/b", "body": {"text": "hello"}})
    context.as_person(LENA).call("things.thing.list", {"month": "2026-10"})
    lena.call("files.file.upload", {"file": receipt})

    assert added == {"ok": True}
    assert portal.signed_in == [LENA]
    assert [(method, path) for method, path, _, _ in portal.calls] == [
        ("POST", "/api/things/a%2Fb/notes"),
        ("GET", "/api/things?month=2026-10"),
        ("POST", "/api/files"),
    ]
    assert {cookie for _, _, cookie, _ in portal.calls} == {f"garden_session=session-{LENA}"}
    assert json.loads(portal.calls[0][3]) == {"text": "hello"}
    assert b'filename="receipt.pdf"' in portal.calls[2][3]


def test_a_refused_or_unknown_call_stops_the_fixture(portal: Portal, tmp_path: Path) -> None:
    lena = FixtureContext(portal.url, tmp_path).as_person(LENA)

    with pytest.raises(FixtureError, match=r"HTTP 409\. The version moved on\."):
        lena.call("things.note.add", {"thing_id": "refused", "body": {}})
    with pytest.raises(FixtureError, match=r"no operation 'things\.thing\.delete'"):
        lena.call("things.thing.delete")
    with pytest.raises(FixtureError, match=r"no argument named \['mnth'\]"):
        lena.call("things.thing.list", {"mnth": "2026-10"})
    with pytest.raises(FixtureError, match="needs the 'thing_id' argument"):
        lena.call("things.note.add", {"body": {}})


def test_setup_facts_are_kept_for_the_graders(tmp_path: Path) -> None:
    context = FixtureContext("http://127.0.0.1:9", tmp_path)

    context.set_up(None)
    context.set_up(lambda _: {"claim_id": "one"})
    context.set_up(lambda _: None)

    assert context.facts == {"claim_id": "one"}


def test_moving_the_clock_signs_everyone_in_again(portal: Portal, tmp_path: Path) -> None:
    context = FixtureContext(portal.url, tmp_path)
    context.as_person(LENA).call("things.thing.list")

    assert context.clock_moved is False
    context.advance(timedelta(days=40))
    context.set_now(datetime(2027, 3, 1, tzinfo=UTC))
    context.as_person(LENA).call("things.thing.list")

    assert context.clock_moved is True
    assert portal.signed_in == [LENA, LENA]
    moves = [json.loads(body) for _, path, _, body in portal.calls if path == EVAL_CLOCK_PATH]
    assert moves == [{"advance_seconds": 3456000.0}, {"now": "2027-03-01T00:00:00+00:00"}]
    with pytest.raises(FixtureError, match="a time with a zone"):
        context.set_now(datetime(2027, 3, 1))


def test_the_clock_path_is_the_one_the_api_mounts() -> None:
    source = (REPO / "backend" / "app" / "eval_clock.py").read_text(encoding="utf-8")

    assert f'EVAL_CLOCK_PATH = "{EVAL_CLOCK_PATH}"' in source
