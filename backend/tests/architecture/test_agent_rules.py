"""The rules of ADR 0032 that a test can see: exports, uploads, versions, confirm and codes.

Each check has an inventory of today's gaps. An inventory only shrinks: fix the route, remove its
entry and lower the count. Never add an entry, because a new route follows the rule.
"""

import copy
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import app as application
from app.main import app
from tests.architecture.agent_rule_checks import (
    RaiseSites,
    StagedUpload,
    StoredUpload,
    code_problems,
    confirm_problems,
    export_problems,
    problem_schema_problems,
    read_raise_sites,
    upload_problems,
    version_problems,
)

# Rule 3: each file export and the JSON read of the same content. None today.
EXPORT_READS: dict[str, str] = {}
# Exports with no JSON read yet, with the reason.
LEGACY_EXPORTS: dict[str, str] = {
    "agent.download.read": "Serves the garden command binary, which has no data to read as JSON.",
}

# Rule 5: each upload, as a staged import or a stored file.
UPLOADS: dict[str, StagedUpload | StoredUpload] = {
    "files.file.upload": StoredUpload("Stores the bytes by digest. Nothing is imported from them."),
    "knowledge.batch.upload": StagedUpload(
        read="knowledge.batch.read", apply="knowledge.batch.approve", code="staged_result_changed"
    ),
}
LEGACY_UPLOADS: frozenset[str] = frozenset()

# Rule 11: updates that do not carry the version they read. None today.
LEGACY_UNVERSIONED: frozenset[str] = frozenset()

# Rule 14: operations whose verb ends a stage, overwrites, changes many records or sends, and that
# are not yet confirm=True.
CONFIRM_EXEMPT: dict[str, str] = {
    "agent.confirmation.decide": "It is the person's own answer to a confirmation.",
}
LEGACY_CONFIRM: frozenset[str] = frozenset(
    {
        "claims.claim.decide",
        "claims.claim.submit",
        "knowledge.batch.approve",
        "knowledge.batch.cancel",
        "knowledge.batch.reject",
        "knowledge.batch.submit",
        "knowledge.document.erase",
    }
)
LEGACY_CONFIRM_COUNT = 7

# Rule 13: the problem schema does not declare `code` yet, and these files raise problems without
# one. The count is exact, so it must be lowered as problems gain a code.
LEGACY_PROBLEM_SCHEMA_WITHOUT_CODE = True
LEGACY_CODES: dict[str, int] = {
    "core/agent/api.py": 1,
    "core/agent/downloads.py": 2,
    "core/agent/model_service.py": 9,
    "core/agent/service.py": 7,
    "core/approvals/service.py": 9,
    "core/files/service.py": 7,
    "core/users/access.py": 2,
    "core/users/oidc.py": 2,
    "core/users/service.py": 17,
    "modules/budgets/lines/service.py": 7,
    "modules/budgets/months/service.py": 1,
    "modules/budgets/variance/service.py": 1,
    "modules/claims/drafting/service.py": 14,
    "modules/claims/review/service.py": 2,
    "modules/knowledge/batches/service.py": 9,
    "modules/knowledge/collections/service.py": 3,
    "modules/knowledge/reading/embedding.py": 3,
    "modules/knowledge/rules.py": 1,
    "modules/knowledge/search/service.py": 1,
    "shared/paging.py": 1,
}
LEGACY_CODES_COUNT = 99

_APP_ROOT = Path(application.__file__).parent


def _sites() -> RaiseSites:
    return read_raise_sites(_APP_ROOT)


def test_every_export_has_a_json_read() -> None:
    problems = export_problems(app.openapi(), reads=EXPORT_READS, legacy=LEGACY_EXPORTS)
    assert not problems, "\n".join(problems)


def test_every_upload_is_stored_or_staged() -> None:
    problems = upload_problems(
        app.openapi(), UPLOADS, legacy=LEGACY_UPLOADS, raised_codes=_sites().codes
    )
    assert not problems, "\n".join(problems)


def test_every_update_carries_a_version() -> None:
    problems = version_problems(app.openapi(), legacy=LEGACY_UNVERSIONED)
    assert not problems, "\n".join(problems)


def test_every_critical_operation_asks_for_confirmation() -> None:
    problems = confirm_problems(app.openapi(), exempt=CONFIRM_EXEMPT, legacy=LEGACY_CONFIRM)
    assert not problems, "\n".join(problems)


def test_every_problem_has_a_stable_code() -> None:
    problems = problem_schema_problems(app.openapi(), legacy=LEGACY_PROBLEM_SCHEMA_WITHOUT_CODE)
    problems += code_problems(_sites(), legacy=LEGACY_CODES)
    assert not problems, "\n".join(problems)


def test_the_legacy_inventories_only_shrink() -> None:
    assert len(LEGACY_CONFIRM) == LEGACY_CONFIRM_COUNT
    assert sum(LEGACY_CODES.values()) == LEGACY_CODES_COUNT
    assert not EXPORT_READS.keys() & LEGACY_EXPORTS.keys()


# A fabricated contract that keeps every rule, so each test below breaks one thing in it.


def _json(schema: dict[str, Any]) -> dict[str, Any]:
    return {"200": {"content": {"application/json": {"schema": schema}}}}


def _contract() -> dict[str, Any]:
    ref = {"$ref": "#/components/schemas/Row"}
    agent = {"confirm": False, "tool": True, "save": True}
    path = {"name": "row_id", "in": "path", "required": True, "schema": {"type": "string"}}
    return {
        "paths": {
            "/rows/export": {
                "get": {
                    "operationId": "demo.row.export",
                    "responses": {"200": {"content": {"text/csv": {"schema": {}}}}},
                    "x-agent": agent,
                }
            },
            "/rows": {
                "get": {"operationId": "demo.row.list", "responses": _json(ref), "x-agent": agent}
            },
            "/imports/{row_id}/files": {
                "post": {
                    "operationId": "demo.row.upload",
                    "parameters": [path],
                    "requestBody": {"content": {"multipart/form-data": {"schema": {}}}},
                    "responses": _json(ref),
                    "x-agent": agent,
                }
            },
            "/imports/{row_id}": {
                "get": {
                    "operationId": "demo.row.read",
                    "parameters": [path],
                    "responses": _json(ref),
                    "x-agent": agent,
                }
            },
            "/imports/{row_id}/apply": {
                "post": {
                    "operationId": "demo.row.apply",
                    "parameters": [path],
                    "responses": _json(ref),
                    "x-agent": {**agent, "confirm": True},
                }
            },
            "/rows/{row_id}": {
                "put": {
                    "operationId": "demo.row.replace",
                    "parameters": [path],
                    "requestBody": {
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Edit"}}
                        }
                    },
                    "responses": _json(ref),
                    "x-agent": agent,
                }
            },
        },
        "components": {
            "schemas": {
                "Row": {"type": "object", "properties": {"id": {"type": "string"}}},
                "Edit": {"type": "object", "properties": {"version": {"type": "integer"}}},
                "Problem": {"type": "object", "properties": {"code": {"type": "string"}}},
            }
        },
    }


_READS = {"demo.row.export": "demo.row.list"}
_STAGED = StagedUpload(read="demo.row.read", apply="demo.row.apply", code="changed")
_CODES = frozenset({"changed"})


def _paths(contract: dict[str, Any]) -> dict[str, Any]:
    return contract["paths"]


def _op(contract: dict[str, Any], path: str, method: str) -> dict[str, Any]:
    return _paths(contract)[path][method]


def test_a_true_fixture_passes() -> None:
    contract = _contract()
    assert export_problems(contract, reads=_READS, legacy={}) == []
    uploads = {"demo.row.upload": _STAGED}
    assert upload_problems(contract, uploads, legacy=frozenset(), raised_codes=_CODES) == []
    assert version_problems(contract, legacy=frozenset()) == []
    assert confirm_problems(contract, exempt={}, legacy=frozenset()) == []
    assert problem_schema_problems(contract, legacy=False) == []


def _upload_problems(contract: dict[str, Any], rule: StagedUpload | StoredUpload) -> list[str]:
    return upload_problems(
        contract, {"demo.row.upload": rule}, legacy=frozenset(), raised_codes=_CODES
    )


def _no_version(contract: dict[str, Any]) -> None:
    contract["components"]["schemas"]["Edit"]["properties"] = {}


def _lone_export(contract: dict[str, Any], read: str = "demo.row.list") -> list[str]:
    return export_problems(contract, reads={"demo.row.export": read}, legacy={})


BROKEN: dict[str, Callable[[], list[str]]] = {}


def _plant(name: str) -> Callable[[Callable[[], list[str]]], Callable[[], list[str]]]:
    def register(check: Callable[[], list[str]]) -> Callable[[], list[str]]:
        BROKEN[name] = check
        return check

    return register


@_plant("an export with no JSON read: an export needs a JSON read")
def _export_without_read() -> list[str]:
    return export_problems(_contract(), reads={}, legacy={})


@_plant("the JSON read demo.row.gone is not an operation")
def _read_missing() -> list[str]:
    return _lone_export(_contract(), "demo.row.gone")


@_plant("must be a GET that answers JSON")
def _read_is_file() -> list[str]:
    return _lone_export(_contract(), "demo.row.export")


@_plant("a JSON read declared for a route that is not an export: it is not an export")
def _read_for_a_list() -> list[str]:
    return export_problems(
        _contract(), reads={**_READS, "demo.row.list": "demo.row.list"}, legacy={}
    )


@_plant("a legacy export with a JSON read: it has a JSON read")
def _legacy_with_read() -> list[str]:
    return export_problems(_contract(), reads=_READS, legacy={"demo.row.export": "a reason"})


@_plant("a stale legacy export: remove this stale legacy export")
def _stale_export() -> list[str]:
    return export_problems(_contract(), reads=_READS, legacy={"demo.row.list": "a reason"})


@_plant("a legacy export without a reason: needs a reason")
def _export_without_reason() -> list[str]:
    return export_problems(_contract(), reads={}, legacy={"demo.row.export": " "})


@_plant("an undeclared upload: declare this upload")
def _undeclared_upload() -> list[str]:
    return upload_problems(_contract(), {}, legacy=frozenset(), raised_codes=_CODES)


@_plant("a stored upload without a reason: a stored upload needs a reason")
def _stored_without_reason() -> list[str]:
    return _upload_problems(_contract(), StoredUpload(" "))


@_plant("an upload read that is a POST: must be a GET")
def _read_is_post() -> list[str]:
    return _upload_problems(
        _contract(), StagedUpload("demo.row.apply", "demo.row.apply", "changed")
    )


@_plant("an apply that cannot be found: does not exist")
def _apply_missing() -> list[str]:
    return _upload_problems(_contract(), StagedUpload("demo.row.read", "demo.row.gone", "changed"))


@_plant("an apply that does not take the staged id: by its id in the path")
def _apply_without_id() -> list[str]:
    contract = _contract()
    _op(contract, "/imports/{row_id}/apply", "post")["parameters"] = []
    return _upload_problems(contract, _STAGED)


@_plant("a read that is not JSON: must answer JSON")
def _staged_read_not_json() -> list[str]:
    contract = _contract()
    _op(contract, "/imports/{row_id}", "get")["responses"] = {"200": {}}
    return _upload_problems(contract, _STAGED)


@_plant("an apply that sits outside the staged result: must sit under the staged result")
def _apply_elsewhere() -> list[str]:
    contract = _contract()
    _paths(contract)["/other/{row_id}"] = _paths(contract).pop("/imports/{row_id}/apply")
    return _upload_problems(contract, _STAGED)


@_plant("an apply whose refusal code is never raised: no problem is raised with the code")
def _code_not_raised() -> list[str]:
    return upload_problems(
        _contract(),
        {"demo.row.upload": _STAGED},
        legacy=frozenset(),
        raised_codes=frozenset(),
    )


@_plant("an upload outside any staged result: named in its path")
def _upload_without_staged_result() -> list[str]:
    contract = _contract()
    _op(contract, "/imports/{row_id}/files", "post")["parameters"] = []
    return _upload_problems(contract, _STAGED)


@_plant("an upload that is not in the contract: does not have")
def _upload_not_there() -> list[str]:
    contract = _contract()
    _op(contract, "/imports/{row_id}/files", "post").pop("requestBody")
    return _upload_problems(contract, _STAGED)


@_plant("an update with no version: takes the version it read")
def _update_without_version() -> list[str]:
    contract = _contract()
    _no_version(contract)
    return version_problems(contract, legacy=frozenset())


@_plant("a legacy update that now has a version: stale legacy update")
def _stale_update() -> list[str]:
    return version_problems(_contract(), legacy=frozenset({"demo.row.replace"}))


@_plant("an update named by its verb with no version: takes the version it read")
def _post_update_without_version() -> list[str]:
    contract = _contract()
    update = copy.deepcopy(_op(contract, "/rows/{row_id}", "put"))
    update["operationId"] = "demo.row.rename"
    _paths(contract)["/rows/{row_id}/rename"] = {"post": update}
    _no_version(contract)
    return version_problems(contract, legacy=frozenset({"demo.row.replace"}))


@_plant("an unconfirmed apply: confirm=True")
def _unconfirmed() -> list[str]:
    contract = _contract()
    _op(contract, "/imports/{row_id}/apply", "post")["x-agent"]["confirm"] = False
    return confirm_problems(contract, exempt={}, legacy=frozenset())


@_plant("a stale confirm legacy entry: remove this stale legacy confirm")
def _stale_confirm() -> list[str]:
    return confirm_problems(_contract(), exempt={}, legacy=frozenset({"demo.row.apply"}))


@_plant("an exemption without a reason: an exemption needs a reason")
def _exempt_without_reason() -> list[str]:
    contract = _contract()
    _op(contract, "/imports/{row_id}/apply", "post")["x-agent"]["confirm"] = False
    return confirm_problems(contract, exempt={"demo.row.apply": " "}, legacy=frozenset())


@_plant("an exemption that no longer applies: remove this stale exempt")
def _stale_exempt() -> list[str]:
    return confirm_problems(_contract(), exempt={"demo.row.apply": "why"}, legacy=frozenset())


@_plant("a problem schema with no code: must declare the code")
def _schema_without_code() -> list[str]:
    contract = _contract()
    contract["components"]["schemas"]["Problem"]["properties"] = {}
    return problem_schema_problems(contract, legacy=False)


@_plant("a legacy flag after the schema gained code: remove the legacy flag")
def _stale_schema_flag() -> list[str]:
    return problem_schema_problems(_contract(), legacy=True)


@_plant("a raise without a code: raised without extensions")
def _raise_without_code() -> list[str]:
    return code_problems(RaiseSites({"a.py": 2}, frozenset()), legacy={"a.py": 1})


@_plant("a legacy count above the truth: lower the legacy count")
def _count_too_high() -> list[str]:
    return code_problems(RaiseSites({"a.py": 1}, frozenset()), legacy={"a.py": 2})


@_plant("a legacy file that no longer raises: lower the legacy count from 1 to 0")
def _file_gone() -> list[str]:
    return code_problems(RaiseSites({}, frozenset()), legacy={"a.py": 1})


@_plant("a code that is not snake case: lower case words")
def _bad_code() -> list[str]:
    return code_problems(RaiseSites({}, frozenset({"Staged-Changed"})), legacy={})


@pytest.mark.parametrize(
    ("problem", "check"), [(k, v) for k, v in BROKEN.items()], ids=range(len(BROKEN))
)
def test_a_broken_fixture_is_named(problem: str, check: Callable[[], list[str]]) -> None:
    expected = problem.split(": ", 1)[-1]
    problems = check()
    assert any(expected in found for found in problems), problems


def test_the_source_scan_reads_a_planted_raise(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("raise Conflict('x')\n", encoding="utf-8")
    (tmp_path / "errors.py").write_text(
        "class ProblemError(Exception): ...\nclass Gone(ProblemError): ...\n", encoding="utf-8"
    )
    (tmp_path / "service.py").write_text(
        "def a():\n    raise Gone('x')\n"
        "def b():\n    raise Gone('x', extensions={'code': 'is_gone'})\n"
        "def c(why):\n    raise Gone('x', extensions={'code': why})\n"
        "def d():\n    raise ValueError('x')\n",
        encoding="utf-8",
    )
    found = read_raise_sites(tmp_path)
    assert found.without_code == {"service.py": 2}
    assert found.codes == {"is_gone"}
