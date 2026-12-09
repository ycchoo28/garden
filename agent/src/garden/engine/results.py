"""What an agent is told about a result before it calls: its JSON Schema, and one line of text.

Both read the operation's success response in the portal's contract. An operation with more than one
success response is not modelled, so it gets neither.
"""

from __future__ import annotations

from typing import Any

from garden.shared import as_object, is_list, is_object

_COMPONENT = "#/components/schemas/"
# Keywords whose value is data, not a schema, so nothing inside them is rewritten.
_DATA_KEYWORDS = ("const", "default", "enum", "example", "examples", "required")
_NAMED_SCHEMAS = ("properties", "patternProperties", "$defs")
_SCALARS = {"string": "strings", "integer": "integers", "number": "numbers"}


def output_schema(openapi: dict[str, Any], operation: dict[str, Any]) -> dict[str, Any] | None:
    """The JSON Schema of an object result, standing alone, for MCP's `outputSchema`.

    MCP allows only an object at the root, so a list, a download and a union have none. Component
    references move into `$defs`, and titles are left out to keep `tools/list` small.
    """
    schema = _json_schema(operation)
    if _target(openapi, schema).get("type") != "object":
        return None
    definitions: dict[str, Any] = {}
    # The root is written out in place; only what it refers to goes into `$defs`.
    root = as_object(_rebase(openapi, _target(openapi, schema), definitions))
    if definitions:
        root["$defs"] = definitions
    return root


def result_line(openapi: dict[str, Any], operation: dict[str, Any]) -> str | None:
    """One sentence naming what comes back, or None when the contract does not say."""
    success = _success(operation)
    if success is None:
        return None
    if not success.get("content"):
        return "Returns nothing."
    schema = _target(openapi, _json_schema(operation))
    if schema.get("type") == "object":
        fields = _fields(schema)
        return f"Returns {fields}." if fields else "Returns an object."
    if schema.get("type") == "array":
        item = _target(openapi, schema.get("items"))
        kind = _fields(item) or _SCALARS.get(str(item.get("type")))
        return f"Returns a list of {kind}." if kind else "Returns a list."
    return None


def _success(operation: dict[str, Any]) -> dict[str, Any] | None:
    """The only 2xx response, if there is exactly one."""
    responses = as_object(operation.get("responses"))
    found = [response for status, response in responses.items() if status.startswith("2")]
    return as_object(found[0]) if len(found) == 1 else None


def _json_schema(operation: dict[str, Any]) -> object:
    content = as_object(as_object(_success(operation)).get("content"))
    return as_object(content.get("application/json")).get("schema")


def _target(openapi: dict[str, Any], schema: object) -> dict[str, Any]:
    """The schema itself, or the component it refers to."""
    fields = as_object(schema)
    ref = fields.get("$ref")
    if isinstance(ref, str) and ref.startswith(_COMPONENT):
        components = as_object(as_object(openapi.get("components")).get("schemas"))
        return as_object(components.get(ref.removeprefix(_COMPONENT)))
    return fields


def _fields(schema: dict[str, Any]) -> str | None:
    names = ", ".join(as_object(schema.get("properties")))
    return f"{{{names}}}" if names else None


def _rebase(openapi: dict[str, Any], node: object, definitions: dict[str, Any]) -> object:
    if is_list(node):
        return [_rebase(openapi, item, definitions) for item in node]
    if not is_object(node):
        return node
    rebased: dict[str, Any] = {}
    for key, value in node.items():
        if key == "title" or key == "discriminator":
            # `discriminator` is OpenAPI's own, and its mapping points into the components.
            continue
        if key == "$ref" and isinstance(value, str) and value.startswith(_COMPONENT):
            name = value.removeprefix(_COMPONENT)
            if name not in definitions:
                definitions[name] = {}  # Taken before the walk, so a recursive schema ends.
                definitions[name] = _rebase(openapi, _target(openapi, node), definitions)
            rebased[key] = f"#/$defs/{name}"
        elif key in _DATA_KEYWORDS:
            rebased[key] = value
        elif key in _NAMED_SCHEMAS:
            rebased[key] = {
                name: _rebase(openapi, item, definitions) for name, item in as_object(value).items()
            }
        else:
            rebased[key] = _rebase(openapi, value, definitions)
    return rebased
