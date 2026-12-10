"""Requests to every critical route, built from the app's own contract.

A new critical route gets its valid and invalid requests here without a new test.
"""

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import select

from app.config import get_settings
from app.core.users.models import Person, RoleGrant
from app.shared.db import session_factory

# Tried in order against a path parameter's pattern. Add one here for a new shape of identifier.
PATTERN_SAMPLES = ("2026-10", "a" * 64)
NOT_JSON = b"{"
JSON_HEADERS = {"Content-Type": "application/json"}


@dataclass(frozen=True)
class Call:
    label: str
    method: str
    url: str
    content: bytes = b""
    body: object = None
    # The same call as a tool's arguments, or None when a tool cannot express it.
    arguments: dict[str, Any] | None = None
    # FastAPI parses a route's JSON body before any dependency, so anyone gets 422 for broken text.
    refused_before_sign_in: bool = False

    async def send(self, client: AsyncClient, headers: dict[str, str]) -> Response:
        if self.content:
            return await client.request(
                self.method, self.url, content=self.content, headers=headers | JSON_HEADERS
            )
        if self.body is not None:
            return await client.request(self.method, self.url, json=self.body, headers=headers)
        return await client.request(self.method, self.url, headers=headers)


def _resolve(contract: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    if "$ref" in schema:
        return contract["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    return schema


def _sample(contract: dict[str, Any], schema: dict[str, Any]) -> Any:
    """The smallest value the schema accepts."""
    schema = _resolve(contract, schema)
    if "anyOf" in schema:
        return _sample(contract, schema["anyOf"][0])
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "object":
        properties = schema.get("properties", {})
        return {n: _sample(contract, properties[n]) for n in schema.get("required", [])}
    if kind == "array":
        return [_sample(contract, schema["items"])] * schema.get("minItems", 0)
    if kind in ("integer", "number"):
        return max(schema.get("minimum", 1), schema.get("exclusiveMinimum", 0) + 1)
    if kind == "boolean":
        return True
    if schema.get("format") == "uuid":
        return str(uuid.uuid4())
    if "pattern" in schema:
        return next(s for s in PATTERN_SAMPLES if re.search(schema["pattern"], s))
    # A parameter with no rule of its own takes any text, such as a file's SHA-256.
    return "a" * max(schema.get("minLength", 0), 64 if "maxLength" not in schema else 1)


def _constrained(schema: dict[str, Any]) -> bool:
    """Whether some text breaks this parameter's schema."""
    return schema.get("type") != "string" or bool({"format", "pattern", "enum"} & schema.keys())


def critical_calls(app: FastAPI, *, by_agent: bool = False) -> dict[str, tuple[Call, list[Call]]]:
    """For each critical operation: one valid call, and every way this test can break it.

    `by_agent` leaves out an operation whose permission no agent may hold, such as an erase.
    """
    contract = app.openapi()
    agent_allowed = {p.name for p in app.state.permissions if p.agent_allowed}
    found: dict[str, tuple[Call, list[Call]]] = {}
    for path, methods in contract["paths"].items():
        for method, operation in methods.items():
            if not operation.get("x-agent", {}).get("confirm"):
                continue
            if by_agent and operation.get("x-permission") not in agent_allowed:
                continue
            parameters = operation.get("parameters", [])
            in_path = {p["name"]: p["schema"] for p in parameters if p["in"] == "path"}
            in_query = {p["name"]: p["schema"] for p in parameters if p["in"] == "query"}
            required_query = {
                p["name"] for p in parameters if p["in"] == "query" and p.get("required")
            }
            values = {name: _sample(contract, schema) for name, schema in in_path.items()}
            query = {name: _sample(contract, in_query[name]) for name in required_query}

            def url(values: dict[str, Any], query: dict[str, Any], *, template: str = path) -> str:
                target = template.format(**values)
                return target + (
                    "?" + "&".join(f"{k}={v}" for k, v in query.items()) if query else ""
                )

            content = operation.get("requestBody", {}).get("content", {})
            schema = content.get("application/json", {}).get("schema")
            assert not content or schema, f"Teach this test the {list(content)} body of {path}."
            body = _sample(contract, schema) if schema else None
            verb = method.upper()

            def call(
                label: str,
                values: dict[str, Any],
                query: dict[str, Any],
                body: object,
                *,
                verb: str = verb,
                url: Callable[[dict[str, Any], dict[str, Any]], str] = url,
            ) -> Call:
                arguments = values | query | ({} if body is None else {"body": body})
                return Call(label, verb, url(values, query), body=body, arguments=arguments)

            good = call("valid", values, query, body)
            bad = [
                call(f"path {name}", values | {name: "not-valid"}, query, body)
                for name, s in in_path.items()
                if _constrained(s)
            ]
            bad += [
                call(f"query {name}", values, query | {name: "not-valid"}, body)
                for name, s in in_query.items()
                if _constrained(s)
            ]
            bad += [
                call(
                    f"query {name} missing",
                    values,
                    {k: v for k, v in query.items() if k != name},
                    body,
                )
                for name in required_query
            ]
            bad.append(
                Call(
                    "body is not JSON",
                    verb,
                    good.url,
                    content=NOT_JSON,
                    refused_before_sign_in=schema is not None,
                )
            )
            if schema:
                model = _resolve(contract, schema)
                full = cast("dict[str, Any]", body)
                bad.append(call("body is a list", values, query, []))
                for name in model.get("required", []):
                    without = {k: v for k, v in full.items() if k != name}
                    bad.append(call(f"body without {name}", values, query, without))
                for name, field in model.get("properties", {}).items():
                    wrong: object = "not-valid" if field.get("type") == "object" else {}
                    changed = full | {name: wrong}
                    bad.append(call(f"body with a wrong {name}", values, query, changed))
            found[operation["operationId"]] = (good, bad)
    assert found, "No critical operation was found."
    return found


async def grant_every_role(app: FastAPI, email: str) -> None:
    """Give the person every role, so an agent of theirs may call every critical route."""
    async with session_factory(get_settings().database_url)() as session:
        person = await session.scalar(select(Person).where(Person.email == email))
        assert person is not None
        held = set(
            await session.scalars(select(RoleGrant.role).where(RoleGrant.person_id == person.id))
        )
        for name in {role.name for role in app.state.roles} - held:
            session.add(RoleGrant(person_id=person.id, role=name))
        await session.commit()
