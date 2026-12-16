"""Every list in the API is declared, and every declaration is still true (ADR 0035)."""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.routing import APIRoute, iter_route_contexts
from sqlalchemy import Column, DateTime, Index, Integer, MetaData, String, Table

from app.composition import MODULES
from app.main import app
from tests.architecture.collection_checks import Place, collection_problems

_CLAIM = ("$.lines", "$.history", "$.history[].steps")
_COLLECTION = ("$.rules", "$.rules[].department_codes")
_BATCH = ("$.risk", "$.access_rules", "$.access_rules[].department_codes", "$.files")
_RESULTS = ("$.results", "$.results[].chunk_ids")

# The lists that existed before the rule. This inventory only shrinks: declare a list, remove its
# entry and lower LEGACY_COUNT. Never add one, because a new list is declared with op(collections=).
LEGACY: dict[str, tuple[str, ...]] = {
    "agent.model.list": ("$.data",),
    "agent.my_login.list": ("$",),
    "budgets.line.history": ("$",),
    "budgets.line.list": ("$",),
    "budgets.month.list": ("$",),
    "budgets.variance.read": ("$",),
    "claims.claim.create": _CLAIM,
    "claims.claim.decide": _CLAIM,
    "claims.claim.read": _CLAIM,
    "claims.claim.submit": _CLAIM,
    "claims.claim.withdraw": _CLAIM,
    "claims.decision.queue": ("$",),
    "claims.line.add": _CLAIM,
    "claims.line.void": _CLAIM,
    "knowledge.batch.approve": _BATCH,
    "knowledge.batch.cancel": _BATCH,
    "knowledge.batch.create": _BATCH,
    "knowledge.batch.list": ("$", "$[].risk"),
    "knowledge.batch.prepare": _BATCH,
    "knowledge.batch.preview": _RESULTS,
    "knowledge.batch.read": _BATCH,
    "knowledge.batch.reject": _BATCH,
    "knowledge.batch.submit": _BATCH,
    "knowledge.batch.undo": _BATCH,
    "knowledge.collection.create": _COLLECTION,
    "knowledge.collection.list": ("$", "$[].rules", "$[].rules[].department_codes"),
    "knowledge.collection.read": _COLLECTION,
    "knowledge.search.run": _RESULTS,
    "knowledge.search_log.list": ("$", "$[].chunk_ids"),
    "users.department.list": ("$",),
    "users.directory.list": ("$",),
    "users.self.read": ("$.roles", "$.permissions"),
}
LEGACY_COUNT = 79

# Bodies the contract cannot describe, so no rule can see a list inside them.
_REDIRECT = "Answers with a redirect to the sign-in page, not a JSON body."
_REPORT = "A stored record whose keys differ by outcome. Its lists are not declared yet."
_REPLAY_BODY = (
    "Holds the replayed critical operation's response body, whose schema varies by operation."
)
UNTYPED: dict[Place, str] = {
    ("agent.cli_approval.start", "$"): _REDIRECT,
    ("agent.confirmation.decide", "$.result.body"): _REPLAY_BODY,
    ("agent.confirmation.read", "$.result.body"): _REPLAY_BODY,
    ("agent.model.chat_completion", "$"): "Passes the model provider's body or stream through.",
    ("files.file.read", "$"): "Answers with the bytes of the file.",
    ("users.session.finish", "$"): _REDIRECT,
    ("users.session.start", "$"): _REDIRECT,
    **{
        (f"knowledge.batch.{verb}", "$.report"): _REPORT
        for verb in (
            "approve",
            "cancel",
            "create",
            "prepare",
            "read",
            "reject",
            "submit",
            "undo",
        )
    },
}
# Routes left out of the contract, by path, with the reason. None today.
HIDDEN_ROUTES: dict[str, str] = {}


def _legacy_places() -> frozenset[Place]:
    return frozenset((name, path) for name, paths in LEGACY.items() for path in paths)


def test_every_list_is_declared_and_true() -> None:
    problems = collection_problems(
        app.openapi(),
        [installed.metadata for installed in MODULES],
        legacy=_legacy_places(),
        untyped=UNTYPED,
    )
    assert not problems, "\n".join(problems)


def test_the_legacy_inventory_only_shrinks() -> None:
    assert len(_legacy_places()) == LEGACY_COUNT


def test_routes_outside_the_contract_have_a_reason() -> None:
    hidden = {
        context.path_format
        for context in iter_route_contexts(app.routes)
        if isinstance(context.original_route, APIRoute)
        and not context.original_route.include_in_schema
    }
    assert hidden == HIDDEN_ROUTES.keys()


# A fabricated contract that keeps every rule, so each test below breaks one thing in it.

_NAME = "demo.row.list"


def _metadata() -> MetaData:
    metadata = MetaData(schema="demo")
    rows = Table(
        "row",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("made_at", DateTime(timezone=True), nullable=False),
        Column("owner_id", Integer, nullable=False),
        Column("name", String, nullable=False),
    )
    _ = Index("ix_row_made_at", rows.c.made_at.desc(), rows.c.id.desc())
    _ = Index("ix_row_name", rows.c.name)
    _ = Index("ix_row_owner_id", rows.c.owner_id)
    return metadata


def _parameter(name: str, schema: dict[str, Any], *, required: bool = False) -> dict[str, Any]:
    return {"name": name, "in": "query", "required": required, "schema": schema}


def _date(name: str) -> dict[str, Any]:
    choices = [{"type": "string", "format": "date-time"}, {"type": "null"}]
    return _parameter(name, {"anyOf": choices})


def _contract() -> dict[str, Any]:
    page = {
        "type": "object",
        "properties": {
            "items": {"type": "array", "items": {"type": "string"}},
            "total": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "offset": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "next": {"anyOf": [{"type": "integer"}, {"type": "string"}, {"type": "null"}]},
        },
    }
    rule = {
        "kind": "paged",
        "table": "demo.row",
        "growth": "time",
        "sort": ["made_at desc", "id desc"],
        "index": "ix_row_made_at",
        "mode": {"kind": "offset", "max_offset": 500},
        "total": "exact",
        "max_items": 100,
    }
    operation = {
        "operationId": _NAME,
        "x-collections": {"$.items": rule},
        "parameters": [
            _parameter("limit", {"type": "integer", "minimum": 1, "maximum": 100, "default": 25}),
            _parameter("offset", {"type": "integer", "minimum": 0, "maximum": 500, "default": 0}),
            _date("made_from"),
            _date("made_to"),
            _parameter("owner_id", {"type": "integer"}, required=True),
        ],
        "responses": {
            "200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/P"}}}}
        },
    }
    return {"paths": {"/rows": {"get": operation}}, "components": {"schemas": {"P": page}}}


def _operation(contract: dict[str, Any]) -> dict[str, Any]:
    return contract["paths"]["/rows"]["get"]


def _rule(contract: dict[str, Any]) -> dict[str, Any]:
    return _operation(contract)["x-collections"]["$.items"]


def _parameter_named(contract: dict[str, Any], name: str) -> dict[str, Any]:
    return next(p for p in _operation(contract)["parameters"] if p["name"] == name)


def _drop_parameter(contract: dict[str, Any], name: str) -> None:
    _operation(contract)["parameters"].remove(_parameter_named(contract, name))


def _page(contract: dict[str, Any]) -> dict[str, Any]:
    return contract["components"]["schemas"]["P"]["properties"]


def _problems(
    contract: dict[str, Any],
    legacy: frozenset[Place] = frozenset(),
    untyped: dict[Place, str] | None = None,
) -> list[str]:
    return collection_problems(contract, [_metadata()], legacy=legacy, untyped=untyped or {})


def _cursor(contract: dict[str, Any], reason: str = "new rows arrive at the top") -> None:
    _rule(contract)["mode"] = {"kind": "cursor", "reason": reason}
    _drop_parameter(contract, "offset")
    token = {"anyOf": [{"type": "string"}, {"type": "null"}]}
    _operation(contract)["parameters"].append(_parameter("cursor", token))


def _narrowed(contract: dict[str, Any], by: str = "owner_id", reason: str = "few rows") -> None:
    _rule(contract)["index"] = {"narrowed_by": by, "reason": reason}


def _bounded(contract: dict[str, Any], cap: int, maximum: int | None) -> None:
    _operation(contract)["x-collections"]["$.items"] = {
        "kind": "bounded",
        "cap": cap,
        "reason": "a fixed set",
    }
    if maximum is not None:
        _page(contract)["items"]["maxItems"] = maximum


@pytest.mark.parametrize(
    "change",
    [
        lambda c: None,
        _cursor,
        _narrowed,
        lambda c: _rule(c).update(total="none"),
        lambda c: _bounded(c, 3, 3),
    ],
    ids=["offset", "cursor", "narrowed", "no-total", "bounded"],
)
def test_a_true_declaration_passes(change: Callable[[dict[str, Any]], None]) -> None:
    contract = _contract()
    change(contract)
    assert _problems(contract) == []


BROKEN: dict[str, tuple[Callable[[dict[str, Any]], object], str]] = {
    "undeclared": (lambda c: _operation(c).pop("x-collections"), "$.items: declare this list"),
    "nested-undeclared": (
        lambda c: _page(c)["items"].update(items={"type": "array", "items": {"type": "string"}}),
        "$.items[]: declare this list",
    ),
    "list-in-a-union": (
        lambda c: _page(c).update(
            total={"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]}
        ),
        "$.total: declare this list",
    ),
    "list-in-a-map": (
        lambda c: _page(c).update(
            total={
                "type": "object",
                "additionalProperties": {"type": "array", "items": {"type": "string"}},
            }
        ),
        "$.total{}: declare this list",
    ),
    "list-not-there": (
        lambda c: _operation(c)["x-collections"].update({"$.gone": {"kind": "export"}}),
        "does not have",
    ),
    "untyped": (lambda c: _page(c).update(total={}), "untyped body needs an exception"),
    "open-object": (
        lambda c: _page(c).update(total={"type": "object", "additionalProperties": True}),
        "untyped body needs an exception",
    ),
    "page-shape": (lambda c: _page(c).pop("offset"), "answered as Page"),
    "no-limit": (lambda c: _drop_parameter(c, "limit"), "needs a limit parameter"),
    "loose-limit": (
        lambda c: _parameter_named(c, "limit")["schema"].pop("maximum"),
        "needs a limit parameter",
    ),
    "loose-offset": (
        lambda c: _parameter_named(c, "offset")["schema"].pop("maximum"),
        "needs an offset parameter",
    ),
    "cursor-no-reason": (lambda c: _cursor(c, " "), "cursor mode needs a reason"),
    "cursor-missing": (
        lambda c: (_cursor(c), _drop_parameter(c, "cursor")),
        "needs an optional cursor",
    ),
    "people-no-total": (
        lambda c: _rule(c).update(growth="people", total="none"),
        "only a list that grows with time",
    ),
    "people-no-filter": (
        lambda c: (
            _rule(c).update(growth="people"),
            [_drop_parameter(c, n) for n in ("made_from", "made_to", "owner_id")],
        ),
        "needs a filter parameter",
    ),
    "time-oldest-first": (
        lambda c: _rule(c).update(sort=["made_at", "id"]),
        "sorted newest first",
    ),
    "time-no-range": (lambda c: _drop_parameter(c, "made_to"), "needs date filters"),
    "tie": (lambda c: _rule(c).update(sort=["made_at desc"]), "end in a unique column"),
    "no-such-table": (lambda c: _rule(c).update(table="demo.gone"), "not in any installed"),
    "no-such-index": (lambda c: _rule(c).update(index="ix_gone"), "there is no index ix_gone"),
    "other-index": (lambda c: _rule(c).update(index="ix_row_name"), "not the sort"),
    "other-direction": (
        lambda c: _rule(c).update(sort=["made_at desc", "id"]),
        "not the sort",
    ),
    "narrowing-optional": (
        lambda c: (_narrowed(c), _parameter_named(c, "owner_id").update(required=False)),
        "must be a required parameter",
    ),
    "narrowing-unindexed": (
        lambda c: (
            _narrowed(c, by="made"),
            _operation(c)["parameters"].append(_parameter("made", {}, required=True)),
        ),
        "no index on demo.row starts with made",
    ),
    "narrowing-no-reason": (lambda c: _narrowed(c, reason=""), "NoIndex needs a reason"),
    "cap-not-enforced": (lambda c: _bounded(c, 3, None), "at most 3 items"),
    "cap-differs": (lambda c: _bounded(c, 3, 4), "at most 3 items"),
}


@pytest.mark.parametrize(("change", "problem"), BROKEN.values(), ids=BROKEN.keys())
def test_a_broken_declaration_is_named(
    change: Callable[[dict[str, Any]], object], problem: str
) -> None:
    contract = _contract()
    _ = change(contract)
    problems = _problems(contract)
    assert any(problem in found for found in problems), problems


def test_inventory_and_exceptions_must_still_apply() -> None:
    place = (_NAME, "$.items")
    undeclared = _contract()
    _ = _operation(undeclared).pop("x-collections")
    assert _problems(undeclared, legacy=frozenset({place})) == []
    assert "stale legacy entry" in _problems(_contract(), legacy=frozenset({place}))[0]
    assert "stale legacy entry" in _problems(_contract(), legacy=frozenset({(_NAME, "$.old")}))[0]
    open_body = _contract()
    _page(open_body)["total"] = {}
    assert _problems(open_body, untyped={(_NAME, "$.total"): "an outside body"}) == []
    assert "needs a reason" in _problems(open_body, untyped={(_NAME, "$.total"): " "})[0]
    assert "stale untyped" in _problems(_contract(), untyped={(_NAME, "$.total"): "gone"})[0]
