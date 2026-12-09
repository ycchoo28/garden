"""Local checks of a tool call against the schema words the portal's contract uses.

They let an agent that holds an old schema recover before a request is sent. They do not replace the
portal's validation. An error names the field and the rule, never the value that was sent.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import suppress
from datetime import date, datetime
from typing import Any
from uuid import UUID

from garden.shared import as_list, as_object, is_list, is_object

_TYPES: dict[str, Callable[[object], bool]] = {
    "object": is_object,
    "array": is_list,
    "string": lambda value: isinstance(value, str),
    "integer": lambda value: (
        type(value) is int or (isinstance(value, float) and value.is_integer())
    ),
    "number": lambda value: type(value) in (int, float),
    "boolean": lambda value: isinstance(value, bool),
    "null": lambda value: value is None,
}
_FORMATS: dict[str, Callable[[str], object]] = {
    "date": date.fromisoformat,
    "date-time": datetime.fromisoformat,
    "uuid": UUID,
}


def argument_errors(
    value: Any, schema: dict[str, Any], field: str = ""
) -> Iterator[dict[str, str]]:
    """Each way `value` does not fit `schema`, as the portal's field errors are shaped."""

    def error(message: str) -> dict[str, str]:
        return {"field": field or "arguments", "message": message}

    def child(name: object) -> str:
        return f"{field}.{name}" if field else str(name)

    kind = schema.get("type")
    if isinstance(kind, str) and kind in _TYPES and not _TYPES[kind](value):
        yield error(f"Expected {kind}.")
        return
    branches = [as_object(branch) for branch in as_list(schema.get("anyOf"))]
    if branches:
        failures = [list(argument_errors(value, branch, field)) for branch in branches]
        if all(failures):
            # An optional field is a type or null, and the type's own errors say the most.
            typed = [
                found
                for branch, found in zip(branches, failures, strict=True)
                if branch.get("type") != "null"
            ]
            yield from typed[0] if len(typed) == 1 else [error("Fits none of the allowed kinds.")]
    if "enum" in schema and value not in as_list(schema["enum"]):
        yield error(f"Must be one of {as_list(schema['enum'])}.")
    if "const" in schema and value != schema["const"]:
        yield error(f"Must be {schema['const']!r}.")

    if is_object(value):
        properties = as_object(schema.get("properties"))
        for name in as_list(schema.get("required")):
            if name not in value:
                yield {"field": child(name), "message": "Field required."}
        for name, item in value.items():
            rule = properties.get(name, schema.get("additionalProperties"))
            if rule is False:
                yield {"field": child(name), "message": "Unexpected field."}
            else:
                yield from argument_errors(item, as_object(rule), child(name))
    elif is_list(value):
        for index, item in enumerate(value):
            yield from argument_errors(item, as_object(schema.get("items")), child(index))
        yield from _bounds(len(value), schema, "minItems", "maxItems", error)
    elif isinstance(value, str):
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            # The portal's patterns may use words Python does not know; it checks those itself.
            with suppress(re.error):
                if re.search(pattern, value) is None:
                    yield error(f"Must match the pattern {pattern}.")
        read = _FORMATS.get(str(schema.get("format")))
        if read is not None:
            try:
                read(value)
            except ValueError:
                yield error(f"Expected the {schema['format']} format.")
        yield from _bounds(len(value), schema, "minLength", "maxLength", error)
    elif type(value) in (int, float):
        yield from _bounds(value, schema, "minimum", "maximum", error)
        floor = schema.get("exclusiveMinimum")
        if isinstance(floor, int | float) and value <= floor:
            yield error(f"Must be more than {floor}.")


def _bounds(
    size: float,
    schema: dict[str, Any],
    lower: str,
    upper: str,
    error: Callable[[str], dict[str, str]],
) -> Iterator[dict[str, str]]:
    least, most = schema.get(lower), schema.get(upper)
    if isinstance(least, int | float) and size < least:
        yield error(f"The {lower} is {least}.")
    if isinstance(most, int | float) and size > most:
        yield error(f"The {upper} is {most}.")
