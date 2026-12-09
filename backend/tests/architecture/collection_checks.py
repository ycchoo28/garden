"""Checks every list of a success response against its declaration (ADR 0035).

Everything here reads the OpenAPI document and the model metadata, so no database is needed.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import MetaData, Table, UniqueConstraint
from sqlalchemy.dialects import postgresql

from app.shared.db import find_table, sort_column, tie_breaker_problem
from app.shared.paging import DEFAULT_LIMIT, MAX_LIMIT

# An operation id and the path of a value in its success response.
Place = tuple[str, str]

_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
_PAGE_FIELDS = {"items", "total", "offset", "next"}
_PAGE_PARAMETERS = {"limit", "offset", "cursor"}


@dataclass
class _Response:
    # The `maxItems` of each list found at a path, and the paths whose shape is not declared.
    lists: dict[str, list[int | None]] = field(default_factory=dict[str, list[int | None]])
    untyped: set[str] = field(default_factory=set[str])
    bodies: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])


def collection_problems(
    openapi: Mapping[str, Any],
    metadatas: Sequence[MetaData],
    *,
    legacy: frozenset[Place],
    untyped: Mapping[Place, str],
) -> list[str]:
    """Why the contract breaks the rule. An empty answer means it holds."""
    problems: list[str] = []
    lists: set[Place] = set()
    open_places: set[Place] = set()
    declared: set[Place] = set()
    for path_item in openapi["paths"].values():
        for method in _METHODS:
            operation = path_item.get(method)
            if operation is None:
                continue
            name = operation["operationId"]
            response = _read_success(openapi, operation)
            rules: dict[str, Any] = operation.get("x-collections", {})
            lists.update((name, path) for path in response.lists)
            open_places.update((name, path) for path in response.untyped)
            declared.update((name, path) for path in rules)
            for path in response.lists:
                if path not in rules and (name, path) not in legacy:
                    problems.append(f"{name} {path}: declare this list with op(collections=...)")
            for path, rule in rules.items():
                if path not in response.lists:
                    problems.append(f"{name} {path}: declares a list the response does not have")
                    continue
                found = _rule_problems(openapi, operation, response, path, rule, metadatas)
                problems.extend(f"{name} {path}: {problem}" for problem in found)
    for name, path in sorted(open_places - untyped.keys()):
        problems.append(f"{name} {path}: an untyped body needs an exception with a reason")
    for name, path in sorted(untyped.keys() - open_places):
        problems.append(f"{name} {path}: remove this stale untyped exception")
    for (name, path), reason in sorted(untyped.items()):
        if not reason.strip():
            problems.append(f"{name} {path}: an untyped exception needs a reason")
    for name, path in sorted((legacy - lists) | (legacy & declared)):
        problems.append(f"{name} {path}: remove this stale legacy entry")
    return problems


def _read_success(openapi: Mapping[str, Any], operation: Mapping[str, Any]) -> _Response:
    found = _Response()
    for status, response in operation.get("responses", {}).items():
        if not status.startswith("2"):
            continue
        for content in response.get("content", {}).values():
            schema = content.get("schema", {})
            found.bodies.append(schema)
            _walk(openapi, schema, "$", frozenset(), found)
    return found


def _resolve(openapi: Mapping[str, Any], schema: Mapping[str, Any]) -> Mapping[str, Any]:
    while "$ref" in schema:
        schema = openapi["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    return schema


def _walk(
    openapi: Mapping[str, Any],
    schema: Any,
    path: str,
    seen: frozenset[str],
    found: _Response,
) -> None:
    if not isinstance(schema, dict):
        return
    node: dict[str, Any] = dict(schema)
    ref = node.get("$ref")
    if ref is not None:
        # A schema that holds itself is walked once on each branch.
        if ref not in seen:
            _walk(openapi, _resolve(openapi, node), path, seen | {ref}, found)
        return
    choices = [choice for key in ("anyOf", "oneOf", "allOf") for choice in node.get(key, [])]
    for choice in choices:
        _walk(openapi, choice, path, seen, found)
    kind = node.get("type")
    if kind is None:
        if not choices and "enum" not in node and "const" not in node:
            found.untyped.add(path)
    elif kind == "array":
        found.lists.setdefault(path, []).append(node.get("maxItems"))
        for item in [node.get("items", {}), *node.get("prefixItems", [])]:
            _walk(openapi, item, f"{path}[]", seen, found)
    elif kind == "object":
        properties = node.get("properties", {})
        for name, value in properties.items():
            _walk(openapi, value, f"{path}.{name}", seen, found)
        extra = node.get("additionalProperties")
        if isinstance(extra, dict) and extra:
            _walk(openapi, extra, f"{path}{{}}", seen, found)
        elif extra not in (None, False) or (extra is None and not properties):
            found.untyped.add(path)


def _rule_problems(
    openapi: Mapping[str, Any],
    operation: Mapping[str, Any],
    response: _Response,
    path: str,
    rule: Mapping[str, Any],
    metadatas: Sequence[MetaData],
) -> Iterable[str]:
    kind = rule.get("kind")
    if kind == "paged":
        yield from _paged_problems(openapi, operation, response, path, rule, metadatas)
        return
    if kind not in ("bounded", "external", "export"):
        yield f"unknown kind {kind!r}"
        return
    if not str(rule.get("reason", "")).strip():
        yield f"{kind} needs a reason"
    if kind == "bounded":
        cap = rule.get("cap")
        if not isinstance(cap, int) or cap < 1:
            yield "a Bounded cap must be 1 or more"
        elif any(maximum != cap for maximum in response.lists[path]):
            yield f"the response schema must hold at most {cap} items, set with list_of"


def _paged_problems(
    openapi: Mapping[str, Any],
    operation: Mapping[str, Any],
    response: _Response,
    path: str,
    rule: Mapping[str, Any],
    metadatas: Sequence[MetaData],
) -> Iterable[str]:
    parameters = {p["name"]: p for p in operation.get("parameters", [])}
    if path != "$.items" or any(
        set(_resolve(openapi, body).get("properties", {})) != _PAGE_FIELDS
        for body in response.bodies
    ):
        yield "a Paged list is answered as Page: items, total, offset and next"
    yield from _parameter_problems(openapi, parameters, rule)

    growth, total = rule["growth"], rule["total"]
    filters = [
        name
        for name, p in parameters.items()
        if p["in"] == "query" and name not in _PAGE_PARAMETERS
    ]
    if total == "none" and growth != "time":
        yield "only a list that grows with time may have no total"
    if growth == "people":
        if not filters:
            yield "a list that grows with people needs a filter parameter"
    elif growth == "time":
        if not rule["sort"][0].lower().endswith(" desc"):
            yield "a list that grows with time is sorted newest first"
        if not _has_date_range(openapi, parameters, filters):
            yield "a list that grows with time needs date filters named <x>_from and <x>_to"
    else:
        yield f"unknown growth {growth!r}"

    table = find_table(rule["table"], metadatas)
    problem = tie_breaker_problem(rule["table"], rule["sort"], metadatas)
    if problem is not None:
        yield problem
    if table is not None:
        yield from _index_problems(table, parameters, rule)


def _parameter_problems(
    openapi: Mapping[str, Any], parameters: Mapping[str, Any], rule: Mapping[str, Any]
) -> Iterable[str]:
    def schema_of(name: str) -> Mapping[str, Any]:
        parameter = parameters.get(name, {})
        return _value_schema(openapi, parameter.get("schema", {}))

    most = rule["max_items"]
    if not 1 <= most <= MAX_LIMIT:
        yield f"max_items must be from 1 to {MAX_LIMIT}"
    limit = schema_of("limit")
    wanted = {"type": "integer", "minimum": 1, "maximum": most, "default": min(DEFAULT_LIMIT, most)}
    if {key: limit.get(key) for key in wanted} != wanted:
        yield f"needs a limit parameter from 1 to {most}, by default {wanted['default']}"
    mode = rule["mode"]
    if mode["kind"] == "offset":
        offset = schema_of("offset")
        bounds = (offset.get("type"), offset.get("minimum"), offset.get("maximum"))
        if bounds != ("integer", 0, mode["max_offset"]):
            yield f"needs an offset parameter from 0 to {mode['max_offset']}"
        if "cursor" in parameters:
            yield "an offset-paged list takes no cursor"
    elif mode["kind"] == "cursor":
        if not mode.get("reason", "").strip():
            yield "cursor mode needs a reason"
        if schema_of("cursor").get("type") != "string" or parameters["cursor"].get("required"):
            yield "needs an optional cursor parameter"
        if "offset" in parameters:
            yield "a cursor-paged list takes no offset"
    else:
        yield f"unknown mode {mode['kind']!r}"


def _value_schema(openapi: Mapping[str, Any], schema: Mapping[str, Any]) -> Mapping[str, Any]:
    """The schema of an optional parameter's value, without its `null` choice."""
    schema = _resolve(openapi, schema)
    choices = [c for c in schema.get("anyOf", []) if c.get("type") != "null"]
    if len(choices) != 1:
        return schema
    outer = {key: value for key, value in schema.items() if key != "anyOf"}
    return {**outer, **_resolve(openapi, choices[0])}


def _has_date_range(
    openapi: Mapping[str, Any], parameters: Mapping[str, Any], filters: Sequence[str]
) -> bool:
    dates = {
        name
        for name in filters
        if _value_schema(openapi, parameters[name]["schema"]).get("format") in ("date", "date-time")
    }
    return any(
        name.endswith("_from") and f"{name.removesuffix('_from')}_to" in dates for name in dates
    )


def _indexes(table: Table) -> dict[str, list[str]]:
    """Each index of the table by name, as the expressions it holds, written like a sort."""
    found: dict[str, list[str]] = {}
    for constraint in [table.primary_key, *table.constraints]:
        if constraint is table.primary_key or isinstance(constraint, UniqueConstraint):
            columns = [column.name for column in constraint.columns]
            if columns:
                found[str(constraint.name)] = columns
    for index in table.indexes:
        found[str(index.name)] = [
            _normalise(
                str(
                    expression.compile(  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
                        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                    )
                ),
                table,
            )
            for expression in index.expressions
        ]
    return found


def _normalise(expression: str, table: Table) -> str:
    text = " ".join(expression.replace('"', "").lower().split())
    for prefix in (f"{table.fullname}.", f"{table.name}."):
        text = text.replace(prefix, "")
    return text.removesuffix(" asc")


def _index_problems(
    table: Table, parameters: Mapping[str, Any], rule: Mapping[str, Any]
) -> Iterable[str]:
    indexes = _indexes(table)
    index = rule["index"]
    if isinstance(index, str):
        if index not in indexes:
            yield f"there is no index {index} on {table.fullname}"
        elif indexes[index] != (wanted := [_normalise(key, table) for key in rule["sort"]]):
            yield f"index {index} holds {indexes[index]}, not the sort {wanted}"
        return
    narrowed_by = index["narrowed_by"]
    if not index["reason"].strip():
        yield "NoIndex needs a reason"
    if not parameters.get(narrowed_by, {}).get("required"):
        yield f"the narrowing filter {narrowed_by} must be a required parameter"
    if not any(sort_column(columns[0]) == narrowed_by for columns in indexes.values()):
        yield f"no index on {table.fullname} starts with {narrowed_by}"
