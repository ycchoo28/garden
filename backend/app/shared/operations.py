"""Route metadata for agents: a stable operation id, a description, and whether it is critical.

Every API route names itself with `op(...)`, so the contract gives agents the same names and
descriptions the screens never show them.
"""

import re
from collections.abc import Mapping
from typing import Any, TypedDict

from app.shared.paging import CollectionRule, Paged

# module.resource.verb, in lower case, with underscores inside a part.
OPERATION_ID_PATTERN = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*")
# Where a list sits in the response body: `$` is the body, `.name` a field, `[]` each item of a list
# and `{}` each value of a map, such as `$.history[].steps`.
COLLECTION_PATH_PATTERN = re.compile(r"\$(\.[A-Za-z_]\w*|\[\]|\{\})*")
# A page is the whole response, so its parameters belong to one list.
PAGE_ITEMS_PATH = "$.items"


class OperationMeta(TypedDict):
    operation_id: str
    description: str
    openapi_extra: dict[str, Any]


def op(
    operation_id: str,
    description: str,
    *,
    confirm: bool,
    tool: bool = True,
    save: bool = True,
    collections: Mapping[str, CollectionRule] | None = None,
) -> OperationMeta:
    """Name a route for the contract. Pass the result to the route decorator as keyword arguments.

    `confirm=True` marks a critical route: an agent tool asks the person before calling it. It is
    written as `x-agent.confirm` in the contract, and every route states it, so it is never unset.

    `tool=False` keeps the route out of the CLI's tools and MCP server, for a route an agent has no
    use for, such as a model gateway that only the portal itself calls.

    `save=False` marks a request that changes data but is limited by its own rules, so it does not
    count against an agent's save limit. Every other save counts.

    `collections` declares each list in the response by its path (see `app.shared.paging`). It is
    written as `x-collections` in the contract.
    """
    if OPERATION_ID_PATTERN.fullmatch(operation_id) is None:
        raise ValueError(f"Operation id {operation_id!r} must be module.resource.verb.")
    if not description.strip():
        raise ValueError(f"Operation {operation_id} needs a description for agents.")
    extra: dict[str, Any] = {"x-agent": {"confirm": confirm, "tool": tool, "save": save}}
    for path, rule in (collections or {}).items():
        if COLLECTION_PATH_PATTERN.fullmatch(path) is None:
            raise ValueError(f"Operation {operation_id} declares an impossible path {path!r}.")
        if isinstance(rule, Paged) and path != PAGE_ITEMS_PATH:
            raise ValueError(f"Operation {operation_id} may only page {PAGE_ITEMS_PATH}.")
    if collections:
        extra["x-collections"] = {path: rule.to_contract() for path, rule in collections.items()}
    return {"operation_id": operation_id, "description": description, "openapi_extra": extra}
