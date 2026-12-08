"""Holds every real response to the `outputSchema` agents are shown for its tool.

The `app` fixture installs it, so each backend test that reaches a tool with an object result also
checks that the result conforms. A client such as an MCP host refuses a result that does not.
"""

import json
import re
from datetime import datetime
from typing import Any

from fastapi import FastAPI
from garden.engine import build_tools
from jsonschema import Draft202012Validator, FormatChecker
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_formats = FormatChecker()


@_formats.checks("date-time", raises=ValueError)
def _is_date_time(value: object) -> bool:
    # RFC 3339 asks for an offset. jsonschema checks this format only with an extra package.
    return not isinstance(value, str) or datetime.fromisoformat(value).tzinfo is not None


def validator(schema: dict[str, Any]) -> Draft202012Validator:
    return Draft202012Validator(schema, format_checker=_formats)


class _CheckResults:
    def __init__(self, app: ASGIApp, built: FastAPI) -> None:
        self._app = app
        self._built = built
        self._routes: list[tuple[str, re.Pattern[str], Draft202012Validator | None]] | None = None

    def _validator(self, scope: Scope) -> Draft202012Validator | None:
        if self._routes is None:
            contract = self._built.openapi()
            permissions = frozenset(
                operation["x-permission"]
                for item in contract["paths"].values()
                for operation in item.values()
                if "x-permission" in operation
            )
            schemas = {
                (tool.method.upper(), tool.path): validator(tool.output_schema)
                for tool in build_tools(contract, permissions)
                if tool.output_schema is not None
            }
            # Every route is listed, and a fixed segment is tried before a parameter, so that
            # "/api/claims/queue" is not read as a claim id.
            self._routes = [
                (
                    method.upper(),
                    re.compile(re.sub(r"\\\{[^}]+\}", "[^/]+", re.escape(path))),
                    schemas.get((method.upper(), path)),
                )
                for path, item in sorted(contract["paths"].items(), key=lambda p: p[0].count("{"))
                for method in item
            ]
        return next(
            (
                found
                for method, path, found in self._routes
                if method == scope["method"] and path.fullmatch(scope["path"])
            ),
            None,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        found: Draft202012Validator | None = None
        body = bytearray()

        async def check(message: Message) -> None:
            nonlocal found
            if message["type"] == "http.response.start" and 200 <= message["status"] < 300:
                found = self._validator(scope)
            elif message["type"] == "http.response.body" and found is not None:
                body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    found.validate(json.loads(body))
            await send(message)

        await self._app(scope, receive, check)


def check_results(app: FastAPI) -> None:
    app.add_middleware(_CheckResults, built=app)
