"""Checks the rules of ADR 0032 that a test can see: exports, uploads, versions, confirm and codes.

The contract checks read the OpenAPI document only. The problem code check reads the source of the
application with `ast`. No database is needed.
"""

import ast
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_METHODS = ("get", "put", "post", "delete", "patch")
_JSON = ("application/json",)
CODE_PATTERN = re.compile(r"[a-z][a-z0-9]*(_[a-z0-9]+)*")


@dataclass(frozen=True)
class StagedUpload:
    """An import: the staged result is read as JSON by id, then applied by that id."""

    read: str
    apply: str
    code: str


@dataclass(frozen=True)
class StoredUpload:
    """A file that is only stored, not imported, so there is nothing to stage."""

    reason: str


Operation = tuple[str, str, Mapping[str, Any]]


def operations(openapi: Mapping[str, Any]) -> dict[str, Operation]:
    """Every operation by its id, with its path and method."""
    found: dict[str, Operation] = {}
    for path, item in openapi["paths"].items():
        for method in _METHODS:
            if method in item:
                found[item[method]["operationId"]] = (method, path, item[method])
    return found


def _resolve(openapi: Mapping[str, Any], schema: Mapping[str, Any]) -> Mapping[str, Any]:
    while "$ref" in schema:
        schema = openapi["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    return schema


def _success(operation: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    return [
        (status, response)
        for status, response in operation.get("responses", {}).items()
        if status.startswith("2") and status != "204"
    ]


def _verb(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _stale(kind: str, listed: Iterable[str], still_true: set[str]) -> list[str]:
    return [f"{name}: remove this stale {kind} entry" for name in sorted(set(listed) - still_true)]


# Rule 3: every file export has a JSON read.

_EXPORT_VERBS = {"export", "download"}


def export_operations(openapi: Mapping[str, Any]) -> set[str]:
    """Reads that answer a file: a media type other than JSON, no body, or a verb that says so."""
    found: set[str] = set()
    for name, (method, _path, operation) in operations(openapi).items():
        if method != "get":
            continue
        successes = _success(operation)
        media = {media for _status, response in successes for media in response.get("content", {})}
        if _verb(name) in _EXPORT_VERBS or media - set(_JSON) or (successes and not media):
            found.add(name)
    return found


def export_problems(
    openapi: Mapping[str, Any], *, reads: Mapping[str, str], legacy: Mapping[str, str]
) -> list[str]:
    """Why an export has no JSON read of the same content. `reads` maps each export to its read."""
    known = operations(openapi)
    exports = export_operations(openapi)
    problems: list[str] = []
    for name in sorted(exports - reads.keys() - legacy.keys()):
        problems.append(f"{name}: an export needs a JSON read, declared in EXPORT_READS")
    for name, read in sorted(reads.items()):
        if name not in exports:
            problems.append(f"{name}: declares a JSON read, but it is not an export")
        elif read not in known:
            problems.append(f"{name}: the JSON read {read} is not an operation")
        else:
            method, _path, operation = known[read]
            media = {m for _status, r in _success(operation) for m in r.get("content", {})}
            if method != "get" or read in exports or not media or media - set(_JSON):
                problems.append(f"{name}: {read} must be a GET that answers JSON")
    problems.extend(_stale("legacy export", legacy, exports))
    problems.extend(
        f"{name}: a legacy export needs a reason" for name in legacy if not legacy[name].strip()
    )
    problems.extend(
        f"{name}: remove from legacy, it has a JSON read"
        for name in sorted(legacy.keys() & reads.keys())
    )
    return problems


# Rule 5: an import is staged.


def _is_multipart(operation: Mapping[str, Any]) -> bool:
    return "multipart/form-data" in operation.get("requestBody", {}).get("content", {})


def _path_parameters(operation: Mapping[str, Any]) -> set[str]:
    return {p["name"] for p in operation.get("parameters", []) if p["in"] == "path"}


def upload_problems(
    openapi: Mapping[str, Any],
    uploads: Mapping[str, StagedUpload | StoredUpload],
    *,
    legacy: frozenset[str],
    raised_codes: frozenset[str],
) -> list[str]:
    """Why a file upload is neither a stored file nor the first step of a staged import."""
    known = operations(openapi)
    found = {name for name, (_m, _p, operation) in known.items() if _is_multipart(operation)}
    problems = [
        f"{name}: declare this upload in UPLOADS as staged or stored"
        for name in sorted(found - uploads.keys() - legacy)
    ]
    for name, rule in sorted(uploads.items()):
        if name not in found:
            problems.append(f"{name}: declares an upload the contract does not have")
        elif isinstance(rule, StoredUpload):
            if not rule.reason.strip():
                problems.append(f"{name}: a stored upload needs a reason")
        else:
            problems.extend(_staged_problems(known, name, rule, raised_codes))
    problems.extend(_stale("legacy upload", legacy, found - uploads.keys()))
    return problems


def _staged_problems(
    known: Mapping[str, Operation], name: str, rule: StagedUpload, raised_codes: frozenset[str]
) -> Iterable[str]:
    _method, path, upload = known[name]
    staged = _path_parameters(upload)
    if not staged:
        yield f"{name}: a staged upload belongs to a staged result named in its path"
    for role, other, wanted in (("read", rule.read, "get"), ("apply", rule.apply, "post")):
        if other not in known:
            yield f"{name}: the {role} operation {other} does not exist"
            continue
        method, other_path, operation = known[other]
        if method != wanted:
            yield f"{name}: the {role} operation {other} must be a {wanted.upper()}"
        if not staged <= _path_parameters(operation):
            yield f"{name}: {other} must take the staged result by its id in the path"
        if not _has_body_or_id(operation, role):
            yield f"{name}: {other} must answer JSON"
        if not other_path.startswith(path.rsplit("/", 1)[0]):
            yield f"{name}: {other} must sit under the staged result"
    if rule.code not in raised_codes:
        yield f"{name}: no problem is raised with the code {rule.code}"


def _has_body_or_id(operation: Mapping[str, Any], role: str) -> bool:
    media = {m for _status, r in _success(operation) for m in r.get("content", {})}
    return media == set(_JSON) if role == "read" else True


# Rule 11: a stale write is detected, so an update carries the version it read.

_UPDATE_VERBS = {"replace", "update", "edit", "rename", "set", "patch", "change"}
_VERSION_FIELDS = {"version", "expected_version"}


def update_operations(openapi: Mapping[str, Any]) -> set[str]:
    return {
        name
        for name, (method, _path, _operation) in operations(openapi).items()
        if method in ("put", "patch") or _verb(name) in _UPDATE_VERBS
    }


def _body_properties(openapi: Mapping[str, Any], operation: Mapping[str, Any]) -> set[str]:
    found: set[str] = set()
    for content in operation.get("requestBody", {}).get("content", {}).values():
        found |= set(_resolve(openapi, content.get("schema", {})).get("properties", {}))
    return found


def _carries_version(openapi: Mapping[str, Any], operation: Mapping[str, Any]) -> bool:
    headers = {p["name"].lower() for p in operation.get("parameters", []) if p["in"] == "header"}
    return bool(_body_properties(openapi, operation) & _VERSION_FIELDS) or "if-match" in headers


def version_problems(openapi: Mapping[str, Any], *, legacy: frozenset[str]) -> list[str]:
    """Why an update could overwrite a change it never read."""
    known = operations(openapi)
    updates = update_operations(openapi)
    problems = [
        f"{name}: an update takes the version it read, as version, expected_version or If-Match"
        for name in sorted(updates)
        if name not in legacy and not _carries_version(openapi, known[name][2])
    ]
    unversioned = {name for name in updates if not _carries_version(openapi, known[name][2])}
    problems.extend(_stale("legacy update", legacy, unversioned))
    return problems


# Rule 14: the operations that need a person's confirmation.

CONFIRM_VERBS = frozenset(
    {
        "approve",
        "apply",
        "archive",
        "cancel",
        "close",
        "decide",
        "delete",
        "erase",
        "lock",
        "notify",
        "publish",
        "reject",
        "reopen",
        "send",
        "submit",
        "undo",
        "withdraw",
    }
)


def confirm_problems(
    openapi: Mapping[str, Any],
    *,
    exempt: Mapping[str, str],
    legacy: frozenset[str],
) -> list[str]:
    """Why an operation that ends a stage, overwrites, changes many records or sends is open."""
    known = operations(openapi)
    problems: list[str] = []
    open_ones: set[str] = set()
    for name, (_method, _path, operation) in known.items():
        confirmed = operation.get("x-agent", {}).get("confirm")
        if _verb(name) in CONFIRM_VERBS and confirmed is not True:
            open_ones.add(name)
    for name in sorted(open_ones - legacy - exempt.keys()):
        problems.append(f"{name}: confirm=True, or an exemption with a reason in CONFIRM_EXEMPT")
    problems.extend(
        f"{name}: an exemption needs a reason" for name, why in exempt.items() if not why.strip()
    )
    problems.extend(_stale("exempt", exempt, open_ones))
    problems.extend(_stale("legacy confirm", legacy, open_ones - exempt.keys()))
    problems.extend(f"{name}: both exempt and legacy" for name in sorted(legacy & exempt.keys()))
    return problems


# Rule 13: a problem carries a stable code.


def problem_schema_problems(openapi: Mapping[str, Any], *, legacy: bool) -> list[str]:
    """Whether the problem document declares its `code` member."""
    declared = "code" in openapi["components"]["schemas"]["Problem"].get("properties", {})
    if legacy and declared:
        return ["Problem: remove the legacy flag, the schema declares code"]
    if not legacy and not declared:
        return ["Problem: the schema must declare the code member"]
    return []


def _problem_classes(trees: Iterable[ast.Module]) -> set[str]:
    classes = {"ProblemError"}
    trees = list(trees)
    grew = True
    while grew:
        grew = False
        for tree in trees:
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.ClassDef)
                    and node.name not in classes
                    and any(_name(base) in classes for base in node.bases)
                ):
                    classes.add(node.name)
                    grew = True
    return classes


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _code_of(call: ast.Call) -> str | None:
    """The literal code passed in `extensions={"code": ...}`, or None when it cannot be seen."""
    for keyword in call.keywords:
        if keyword.arg == "extensions" and isinstance(keyword.value, ast.Dict):
            for key, value in zip(keyword.value.keys, keyword.value.values, strict=True):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "code"
                    and isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                ):
                    return value.value
    return None


@dataclass(frozen=True)
class RaiseSites:
    without_code: dict[str, int]
    codes: frozenset[str]


def read_raise_sites(root: Path) -> RaiseSites:
    """Each source file under `root` with how many problems it raises without a literal code."""
    files = [p for p in sorted(root.rglob("*.py")) if "tests" not in p.relative_to(root).parts]
    trees = {path: ast.parse(path.read_text(encoding="utf-8")) for path in files}
    classes = _problem_classes(trees.values())
    missing: dict[str, int] = {}
    codes: set[str] = set()
    for path, tree in trees.items():
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)):
                continue
            if _name(node.exc.func) not in classes:
                continue
            code = _code_of(node.exc)
            if code is None:
                key = path.relative_to(root).as_posix()
                missing[key] = missing.get(key, 0) + 1
            else:
                codes.add(code)
    return RaiseSites(missing, frozenset(codes))


def code_problems(sites: RaiseSites, *, legacy: Mapping[str, int]) -> list[str]:
    """Why a raised problem has no stable code. A legacy count is exact, so it only shrinks."""
    problems = [
        f"code {code}: a code is lower case words joined by underscores"
        for code in sorted(sites.codes)
        if CODE_PATTERN.fullmatch(code) is None
    ]
    for path in sorted(sites.without_code.keys() | legacy.keys()):
        found, allowed = sites.without_code.get(path, 0), legacy.get(path, 0)
        if found > allowed:
            problems.append(
                f'{path}: {found - allowed} problem(s) raised without extensions={{"code": ...}}'
            )
        elif found < allowed:
            problems.append(f"{path}: lower the legacy count from {allowed} to {found}")
    return problems
