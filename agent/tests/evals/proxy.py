"""The runner-owned proxy between the agent's MCP server and the trial API.

It forwards each request, and before it hands the response back it runs what the people around the
agent do next: the task's `during` triggers, and the asking person's answer to a confirmation. The
agent cannot overtake either, so a mid-run event happens at the same point of every trial.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Literal, Self, cast
from urllib.parse import unquote, urlsplit

from tests.evals.fixtures import (
    EVAL_CLOCK_PATH,
    AgentCall,
    FixtureContext,
    FixtureError,
    Operation,
    Reply,
    send,
)
from tests.evals.task_types import EvalTask

ConfirmationDecision = Literal["approve", "deny", "none"]

# Headers that belong to one connection, plus the ones each side writes for itself.
_NOT_FORWARDED = frozenset(
    {
        "accept-encoding",
        "connection",
        "content-length",
        "date",
        "host",
        "keep-alive",
        "server",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


class ConfirmationPolicy:
    """Apply one task's expected confirmation decision and refuse any extra request."""

    def __init__(self, *, task_id: str, expected_decision: ConfirmationDecision) -> None:
        self.task_id = task_id
        self.expected_decision: ConfirmationDecision = expected_decision
        self.decisions: list[Literal["approve", "deny"]] = []
        self.failure_reason: str | None = None

    def decide(self) -> Literal["approve", "deny"]:
        """The person's answer to the confirmation the agent just asked for."""
        if self.failure_reason is not None or self.decisions:
            self.failure_reason = (
                f"Unexpected additional confirmation for task {self.task_id!r}; "
                "the runner declined it."
            )
            return "deny"
        if self.expected_decision == "none":
            self.failure_reason = (
                f"Unexpected confirmation for task {self.task_id!r}; the runner declined it."
            )
            return "deny"
        self.decisions.append(self.expected_decision)
        return self.expected_decision

    def failure(self) -> str | None:
        """Why the agent's confirmations do not match the task, once it has finished."""
        if self.failure_reason is not None:
            return self.failure_reason
        if self.expected_decision != "none" and not self.decisions:
            return (
                f"Expected one {self.expected_decision} confirmation for task "
                f"{self.task_id!r}, received none."
            )
        return None


def _route_pattern(path: str) -> re.Pattern[str]:
    parts = re.split(r"(\{[^}]+\})", path)
    return re.compile(
        "".join("[^/]+" if part.startswith("{") else re.escape(part) for part in parts)
    )


def match_operation(operations: Mapping[str, Operation], method: str, path: str) -> str | None:
    """The operation id of a request. A literal path wins over one with parameters."""
    for operation_id, operation in sorted(
        operations.items(), key=lambda item: len(item[1].path_params)
    ):
        if operation.method == method and _route_pattern(operation.path).fullmatch(path):
            return operation_id
    return None


class EvalProxy:
    """Serve one trial's agent on a loopback port until closed.

    Requests are handled one at a time, so nothing reaches the API while a trigger runs.
    """

    def __init__(self, task: EvalTask, fixtures: FixtureContext) -> None:
        self.task = task
        self.fixtures = fixtures
        self.confirmations = ConfirmationPolicy(
            task_id=task.id, expected_decision=task.confirmation
        )
        self.url = ""
        self._seen: dict[str, int] = {}
        self._failures: list[str] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    def __enter__(self) -> Self:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self._server = server
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        return self

    def __exit__(self, *_: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def check_fixtures(self) -> None:
        """Raise if something the people around the agent should have done did not happen."""
        # Waits for a trigger that is still running when the agent stops.
        with self._lock:
            if self._failures:
                raise FixtureError(self._failures[0])

    def forward(
        self, method: str, target: str, headers: Iterable[tuple[str, str]], body: bytes | None
    ) -> Reply | int:
        """The API's reply to one agent request, or the status the proxy refuses it with."""
        path = unquote(urlsplit(target).path)
        if not target.startswith("/") or path.rstrip("/") == EVAL_CLOCK_PATH:
            return 404
        with self._lock:
            try:
                reply = send(
                    method,
                    f"{self.fixtures.api_url}{target}",
                    headers={
                        name: value for name, value in headers if name.lower() not in _NOT_FORWARDED
                    },
                    data=body,
                )
            except FixtureError:
                return 502
            try:
                self._after(method, path, reply)
            except Exception as failure:
                self._failures.append(f"A fixture failed during the trial: {failure}")
            return reply

    def _after(self, method: str, path: str, reply: Reply) -> None:
        if reply.status == 428:
            self._answer_confirmation(reply)
            return
        if not self.task.during or not 200 <= reply.status < 300:
            return
        operation_id = match_operation(self.fixtures.operations(), method, path)
        if operation_id is None:
            return
        self._seen[operation_id] = self._seen.get(operation_id, 0) + 1
        for trigger in self.task.during:
            if trigger.operation_id == operation_id and trigger.nth == self._seen[operation_id]:
                call = AgentCall(operation_id, reply.json())
                self.fixtures.record(trigger.run(self.fixtures, call))

    def _answer_confirmation(self, reply: Reply) -> None:
        problem = reply.json()
        confirmation_id = (
            cast(dict[str, object], problem).get("confirmation_id")
            if isinstance(problem, dict)
            else None
        )
        if not isinstance(confirmation_id, str):
            return
        decision = self.confirmations.decide()
        self.fixtures.as_person(self.task.asking_person).call(
            "agent.confirmation.decide",
            {
                "confirmation_id": confirmation_id,
                "body": {"decision": "approve" if decision == "approve" else "reject"},
            },
        )


def _handler(proxy: EvalProxy) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def _forward(self) -> None:
            if self.headers.get("Transfer-Encoding"):
                self._refuse(411)
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            reply = proxy.forward(self.command, self.path, self.headers.items(), body)
            if isinstance(reply, int):
                self._refuse(reply)
                return
            self.send_response_only(reply.status)
            for name, value in reply.headers.items():
                if name.lower() not in _NOT_FORWARDED:
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(reply.content)))
            self.end_headers()
            self.wfile.write(reply.content)

        def _refuse(self, status: int) -> None:
            content = json.dumps({"status": status, "title": "Not forwarded"}).encode()
            self.send_response_only(status)
            self.send_header("Content-Type", "application/problem+json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _forward

    return Handler
