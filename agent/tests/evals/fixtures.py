"""Task preconditions: what the people around the agent do in one trial.

A fixture changes the trial world only through the trial's real API, as a named person with a
browser session. It never writes to the database, so validation, audit rows and module boundaries
hold for the world the agent finds, and its calls are never the agent's tool calls or saves.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import Message
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, cast
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from garden.engine.client import UploadFile, encode_multipart

JsonObject = dict[str, object]
Facts = Mapping[str, object]

EVAL_CLOCK_PATH = "/api/internal/eval-clock"
_SESSION_COOKIE = "garden_session"
_TIMEOUT_SECONDS = 60


class FixtureError(RuntimeError):
    """A precondition could not be set up, so the trial says nothing about the agent."""


@dataclass(frozen=True)
class AgentCall:
    """One successful call of the agent's, as a `during` trigger sees it."""

    operation_id: str
    response: object


Setup = Callable[["FixtureContext"], "Facts | None"]


@dataclass(frozen=True)
class After:
    """Run a fixture after the agent's `nth` successful call to an operation returns.

    The agent receives the response only once the fixture has finished.
    """

    operation_id: str
    run: Callable[[FixtureContext, AgentCall], Facts | None]
    nth: int = 1


@dataclass(frozen=True)
class Operation:
    method: str
    path: str
    path_params: tuple[str, ...]
    query_params: tuple[str, ...]
    takes_body: bool
    form_fields: tuple[str, ...]
    file_fields: tuple[str, ...]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        return None


@dataclass(frozen=True)
class Reply:
    status: int
    headers: Message
    content: bytes

    def json(self) -> object:
        if not self.content:
            return None
        try:
            return cast(object, json.loads(self.content))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self.content.decode("utf-8", "replace")


def send(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    data: bytes | None = None,
) -> Reply:
    """One HTTP request, with redirects and error statuses returned rather than followed."""
    request = Request(url, data=data, method=method, headers=dict(headers or {}))
    try:
        with build_opener(_NoRedirect).open(request, timeout=_TIMEOUT_SECONDS) as response:
            return Reply(response.status, response.headers, response.read())
    except HTTPError as error:
        with error:
            return Reply(error.code, error.headers, error.read())
    except (URLError, TimeoutError, ConnectionError) as error:
        raise FixtureError(f"Could not reach {urlsplit(url).path}: {error}.") from error


def operations_from(openapi: object) -> dict[str, Operation]:
    """Every operation of the contract by id, including those no agent may call."""
    document = _object(openapi, "The API contract")
    found: dict[str, Operation] = {}
    for path, item in _object(document.get("paths"), "The API contract's paths").items():
        for method, value in _object(item, path).items():
            if not isinstance(value, dict):
                continue
            operation = cast(JsonObject, value)
            operation_id = operation.get("operationId")
            if not isinstance(operation_id, str):
                continue
            parameters = cast(list[JsonObject], operation.get("parameters", []))
            body = cast(JsonObject, operation.get("requestBody", {}))
            content = cast(dict[str, JsonObject], body.get("content", {}))
            form = content.get("multipart/form-data")
            fields = _properties(document, form) if form is not None else {}
            found[operation_id] = Operation(
                method=method.upper(),
                path=path,
                path_params=tuple(str(p["name"]) for p in parameters if p.get("in") == "path"),
                query_params=tuple(str(p["name"]) for p in parameters if p.get("in") == "query"),
                takes_body="application/json" in content,
                form_fields=tuple(fields),
                file_fields=tuple(
                    name
                    for name, schema in fields.items()
                    if schema.get("format") == "binary" or "contentMediaType" in schema
                ),
            )
    return found


def _properties(document: JsonObject, media: JsonObject) -> dict[str, JsonObject]:
    schema = cast(JsonObject, media.get("schema", {}))
    reference = schema.get("$ref")
    if isinstance(reference, str):
        schema = document
        for part in reference.removeprefix("#/").split("/"):
            schema = cast(JsonObject, schema[part])
    return cast(dict[str, JsonObject], schema.get("properties", {}))


def _object(value: object, label: str) -> JsonObject:
    if not isinstance(value, dict):
        raise FixtureError(f"{label} is not a JSON object.")
    return cast(JsonObject, value)


class Person:
    """One person using the portal in a browser."""

    def __init__(self, context: FixtureContext, email: str) -> None:
        self.email = email
        self._context = context
        self._session: str | None = None

    def call(self, operation_id: str, arguments: Mapping[str, object] | None = None) -> object:
        """Call an operation with the arguments its agent tool takes.

        Path and query parameters go by name, a JSON body goes in `body`, and a file field takes
        a local path. Anything but success raises `FixtureError`.
        """
        operation = self._context.operation(operation_id)
        values = dict(arguments or {})
        path = operation.path
        for name in operation.path_params:
            if name not in values:
                raise FixtureError(f"{operation_id} needs the {name!r} argument.")
            path = path.replace("{" + name + "}", quote(str(values.pop(name)), safe=""))
        query = {name: values.pop(name) for name in operation.query_params if name in values}
        if query:
            path = f"{path}?{urlencode(query)}"
        headers = {"Accept": "application/json", "Cookie": self._cookie()}
        data: bytes | None = None
        if operation.takes_body and "body" in values:
            data = json.dumps(values.pop("body")).encode()
            headers["Content-Type"] = "application/json"
        elif operation.form_fields:
            data, headers["Content-Type"] = self._form(operation, values)
        if values:
            raise FixtureError(f"{operation_id} takes no argument named {sorted(values)}.")
        reply = send(operation.method, f"{self._context.api_url}{path}", headers=headers, data=data)
        if not 200 <= reply.status < 300:
            problem = reply.json()
            detail = (
                cast(JsonObject, problem).get("detail", "") if isinstance(problem, dict) else ""
            )
            raise FixtureError(
                f"{self.email} could not call {operation_id}: HTTP {reply.status}. {detail}".strip()
            )
        return reply.json()

    def create_agent_login(self, device: str) -> str:
        """The token of a new agent login the person approved for a device."""
        created = _object(
            self.call("agent.my_login.create", {"body": {"device": device, "expires_in_days": 30}}),
            "The new agent login",
        )
        token = created.get("token")
        if not isinstance(token, str):
            raise FixtureError(f"{self.email} got no token for the new agent login.")
        return token

    def _form(self, operation: Operation, values: dict[str, object]) -> tuple[bytes, str]:
        parts: list[UploadFile] = []
        for name in operation.form_fields:
            if name not in values:
                continue
            value = values.pop(name)
            if name in operation.file_fields:
                path = Path(str(value))
                parts.append(
                    UploadFile(
                        name=name,
                        data=path.read_bytes(),
                        filename=path.name,
                        content_type="application/pdf",
                    )
                )
            else:
                parts.append(UploadFile(name=name, data=str(value).encode()))
        return encode_multipart(parts)

    def _cookie(self) -> str:
        if self._session is None:
            self._session = self._sign_in()
        return f"{_SESSION_COOKIE}={self._session}"

    def sign_out(self) -> None:
        """Forget the browser session, so the next call signs in again."""
        self._session = None

    def _sign_in(self) -> str:
        """The browser's sign-in at the fake identity provider, without a browser."""
        started = send("GET", f"{self._context.api_url}/auth/login")
        authorize = started.headers.get("Location")
        if started.status != 302 or authorize is None:
            raise FixtureError(f"The sign-in did not start: HTTP {started.status}.")
        claims = json.dumps({"sub": self.email, "email": self.email})
        chosen = send(
            "POST",
            authorize,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=urlencode({"username": self.email, "claims": claims}).encode(),
        )
        callback = chosen.headers.get("Location")
        if callback is None:
            raise FixtureError(f"The identity provider refused {self.email}: HTTP {chosen.status}.")
        # The provider returns to the portal's public address; the API serves the callback.
        finished = send("GET", f"{self._context.api_url}/auth/callback?{urlsplit(callback).query}")
        for cookie in finished.headers.get_all("Set-Cookie") or []:
            name, _, value = cookie.split(";", 1)[0].partition("=")
            if name == _SESSION_COOKIE and value:
                return value
        raise FixtureError(f"{self.email} could not sign in: HTTP {finished.status}.")


class FixtureContext:
    """The trial world as its fixtures see it."""

    def __init__(self, api_url: str, workspace: Path) -> None:
        self.api_url = api_url.rstrip("/")
        self.workspace = workspace
        self.facts: dict[str, object] = {}
        self.clock_moved = False
        self._people: dict[str, Person] = {}
        self._operations: dict[str, Operation] | None = None

    def as_person(self, email: str) -> Person:
        return self._people.setdefault(email, Person(self, email))

    def set_now(self, now: datetime) -> None:
        """Set the time the trial's API reads. It keeps running from there."""
        if now.tzinfo is None:
            raise FixtureError("The trial clock needs a time with a zone.")
        self._move_clock({"now": now.isoformat()})

    def advance(self, by: timedelta) -> None:
        """Move the time the trial's API reads."""
        self._move_clock({"advance_seconds": by.total_seconds()})

    def _move_clock(self, body: JsonObject) -> None:
        reply = send(
            "POST",
            f"{self.api_url}{EVAL_CLOCK_PATH}",
            headers={"Content-Type": "application/json"},
            data=json.dumps(body).encode(),
        )
        if reply.status != 200:
            raise FixtureError(f"The trial clock did not move: HTTP {reply.status}.")
        self.clock_moved = True
        # Browser sessions end after idle minutes of the app's time, so everyone signs in again.
        for person in self._people.values():
            person.sign_out()

    def set_up(self, setup: Setup | None) -> None:
        """Run a task's setup once, after the database clone and before anyone works on it."""
        if setup is not None:
            self.record(setup(self))

    def record(self, facts: Facts | None) -> None:
        """Keep what a fixture returned for the graders."""
        self.facts.update(facts or {})

    def operations(self) -> dict[str, Operation]:
        if self._operations is None:
            reply = send("GET", f"{self.api_url}/api/openapi.json")
            if reply.status != 200:
                raise FixtureError(f"The API contract could not be read: HTTP {reply.status}.")
            self._operations = operations_from(reply.json())
        return self._operations

    def operation(self, operation_id: str) -> Operation:
        operation = self.operations().get(operation_id)
        if operation is None:
            raise FixtureError(f"The API has no operation {operation_id!r}.")
        return operation
