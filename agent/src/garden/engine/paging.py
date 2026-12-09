"""What an agent is told about a paged list: how it pages, and when an answer is only a part.

Both read the portal's published `x-collections` declaration, so every paged tool says the same.
The result itself is never changed: the note travels beside it.
"""

from __future__ import annotations

from typing import Any

from garden.shared import as_list, as_object, is_list, is_object

# Only for a contract whose `limit` parameter publishes no default.
_FALLBACK_LIMIT = 25


def paged_rule(operation: dict[str, Any]) -> dict[str, Any] | None:
    """The declaration of the operation's paged list, if it has one."""
    rule = as_object(as_object(operation.get("x-collections")).get("$.items"))
    return rule if rule.get("kind") == "paged" else None


def _mode(rule: dict[str, Any]) -> str:
    return "cursor" if as_object(rule.get("mode")).get("kind") == "cursor" else "offset"


def paging_line(rule: dict[str, Any], default_limit: object = None) -> str:
    """The sentence added to a paged tool's description.

    `default_limit` is the default of the operation's `limit` parameter, as the contract gives it.
    """
    most = rule.get("max_items", 100)
    mode = _mode(rule)
    size = default_limit if type(default_limit) is int else min(_FALLBACK_LIMIT, most)
    line = (
        f"Paged by {mode}: one call returns {size} items unless you set "
        f"limit, at most {most}. To read more, call again with {mode} set to next and the same "
        "filters, until next is null."
    )
    if mode == "offset":
        line += " Check total on every page, and start again from the first page if it changed."
    return line


def partial_note(
    rule: dict[str, Any] | None, result: object, *, as_flag: bool = False
) -> str | None:
    """What to tell the agent when the result holds only a part of the list, otherwise None.

    With `as_flag`, the way on is written as the command's flag with its value, for a person whose
    output does not show `next`.
    """
    if rule is None or not is_object(result) or not is_list(result.get("items")):
        return None
    count = len(as_list(result.get("items")))
    total = result.get("total")
    following = result.get("next")
    if following is None and not result.get("offset") and (total is None or count >= total):
        return None
    shown = f"Showing {count}" if total is None else f"Showing {count} of {total}"
    if following is None:
        return (
            f"{shown}. This is the last page, not the whole list. "
            "Narrow the filters to read further."
        )
    mode = _mode(rule)
    if as_flag:
        way_on = f"--{mode} {following}"
    else:
        way_on = f"{mode} set to {following if mode == 'offset' else 'the value of next'}"
    note = f"{shown}. This is not the whole list: call again with {way_on} and the same filters."
    if mode == "offset":
        note += " If total changes, start again from the first page."
    return note
