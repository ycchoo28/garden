"""A fake portal for the CLI tests: the contract, the signed-in person, the confirmation gate,
and the CLI login PKCE exchange. It answers the same headers and problems as the real portal."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

CONFIRMATION_HEADER = "x-garden-confirmation"
GOOD_TOKEN = "ag_good-token"
BATCH_UPLOAD = re.compile(r"/api/knowledge/batches/([^/]+)/files")


@dataclass
class Upload:
    """One multipart upload the portal received, and the status it answered with."""

    route: str
    status: int
    field: str
    filename: str
    content_type: str
    data: bytes
    fields: dict[str, str]


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


@dataclass
class FakePortal:
    version: str = "v1"
    min_cli: str = "0.1.0"
    permissions: list[str] = field(
        default_factory=lambda: [
            "files.view",
            "files.delete",
            "files.upload",
            "knowledge.batch.prepare",
        ]
    )
    # Makes the file upload gated, as a critical route is. The real contract does not gate uploads.
    gate_uploads: bool = False
    uploads: list[Upload] = field(default_factory=lambda: list[Upload]())
    name: str = "Marcus Lee"
    confirmations: dict[str, str] = field(default_factory=lambda: dict[str, str]())
    confirmation_actions: dict[str, Callable[[], tuple[int, Any]]] = field(
        default_factory=lambda: dict[str, Callable[[], tuple[int, Any]]]()
    )
    confirmation_results: dict[str, dict[str, Any]] = field(
        default_factory=lambda: dict[str, dict[str, Any]]()
    )
    confirmation_meta: dict[str, dict[str, Any]] = field(
        default_factory=lambda: dict[str, dict[str, Any]]()
    )
    retries: list[str] = field(default_factory=lambda: list[str]())
    deleted: list[str] = field(default_factory=lambda: list[str]())
    authorizations: dict[str, tuple[str, str]] = field(
        default_factory=lambda: dict[str, tuple[str, str]]()
    )
    logins: list[dict[str, Any]] = field(default_factory=lambda: list[dict[str, Any]]())
    # The files the installer fetches, by name. Each is served from the manifest below.
    downloads: dict[str, bytes] = field(default_factory=lambda: dict[str, bytes]())
    # The model the gateway names as `default`. None means the portal names no model.
    model_default: str | None = "deepseek-v4-flash"
    # What the person does with a confirmation once it is polled. None means nobody answers.
    auto_decision: str | None = None
    # How many polls find the confirmation still pending before the person answers.
    polls_before_decision: int = 0
    polls: dict[str, int] = field(default_factory=lambda: dict[str, int]())
    # How long a confirmation stays open, from the moment the portal asks for it.
    expires_in_seconds: float = 600.0
    # Some database drivers return UTC timestamps without an offset.
    naive_confirmation_expiry: bool = False
    # Routes a test adds to the contract. Each answers with the method, path and JSON body it got.
    extra_paths: dict[str, dict[str, Any]] = field(
        default_factory=lambda: dict[str, dict[str, Any]]()
    )
    # What an extra route answers, by path, in place of what it received.
    extra_replies: dict[str, Any] = field(default_factory=lambda: dict[str, Any]())
    # The status an extra route answers with, by path, when it is not 200.
    extra_statuses: dict[str, int] = field(default_factory=lambda: dict[str, int]())
    # The extra routes that were called, as "METHOD /path".
    extra_calls: list[str] = field(default_factory=lambda: list[str]())
    # The stored files, by SHA-256: the headers and bytes of each download. Any other SHA-256 is
    # answered with a small JSON object.
    files: dict[str, tuple[dict[str, str], bytes]] = field(
        default_factory=lambda: dict[str, tuple[dict[str, str], bytes]]()
    )
    logouts: list[str] = field(default_factory=lambda: list[str]())
    # Counts for tests: how often the contract is fetched, and how often the person's permissions
    # are read.
    contract_fetches: int = 0
    me_reads: int = 0
    # Logins accepted besides GOOD_TOKEN, so one test can hold several CLI logins at once.
    extra_tokens: frozenset[str] = frozenset()
    # Leave the contract version header off every response, or fail the contract document.
    omit_contract_header: bool = False
    contract_down: bool = False
    url: str = ""
    _server: ThreadingHTTPServer | None = None

    def start(self) -> None:
        portal = self

        class Handler(_Handler):
            fake = portal

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._server.server_address[:2]
        self.url = f"http://{host}:{port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    def decide(self, confirmation_id: str, status: str) -> None:
        if status == "approved":
            action = self.confirmation_actions.pop(confirmation_id, None)
            if action is not None:
                http_status, body = action()
                self.confirmation_results[confirmation_id] = {
                    "success": 200 <= http_status < 300,
                    "http_status": http_status,
                    "body": body,
                }
                self.confirmations[confirmation_id] = "used"
                return
        self.confirmations[confirmation_id] = status

    def answer(self, confirmation_id: str) -> str:
        """The status the person's browser shows now. With auto_decision set, the person answers
        once the confirmation has been polled polls_before_decision times while still pending."""
        status = self.confirmations.get(confirmation_id, "pending")
        if status == "pending" and self.auto_decision is not None:
            seen = self.polls.get(confirmation_id, 0)
            self.polls[confirmation_id] = seen + 1
            if seen >= self.polls_before_decision:
                self.decide(confirmation_id, self.auto_decision)
                status = self.confirmations[confirmation_id]
        return status

    def contract(self) -> dict[str, Any]:
        item_params = [
            {"name": "sha256", "in": "path", "required": True, "schema": {"type": "string"}}
        ]
        file_upload = {
            "operationId": "files.file.upload",
            "description": "Upload one file. Accepts PDF, PNG, JPEG or plain text.",
            "x-agent": {"confirm": self.gate_uploads, "tool": True, "save": True},
            "x-permission": "files.upload",
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "file": {
                                    "type": "string",
                                    "contentMediaType": "application/octet-stream",
                                    "title": "File",
                                }
                            },
                            "required": ["file"],
                        }
                    }
                },
            },
        }
        batch_upload = {
            "operationId": "knowledge.batch.upload",
            "description": "Add one Markdown, text or PDF file to a batch that is still uploading.",
            "x-agent": {"confirm": False, "tool": True, "save": True},
            "x-permission": "knowledge.batch.prepare",
            "parameters": [
                {
                    "name": "batch_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string", "format": "uuid"},
                }
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "file": {
                                    "type": "string",
                                    "contentMediaType": "application/octet-stream",
                                    "title": "File",
                                },
                                "translation_group": {
                                    "anyOf": [
                                        {"maxLength": 200, "type": "string"},
                                        {"type": "null"},
                                    ],
                                    "title": "Translation Group",
                                },
                            },
                            "required": ["file"],
                        }
                    }
                },
            },
        }
        files_path: dict[str, Any] = {"post": file_upload}
        paths: dict[str, Any] = {
            "/api/knowledge/batches/{batch_id}/files": {"post": batch_upload},
            "/api/files": files_path,
            "/api/files/{sha256}": {
                "get": {
                    "operationId": "files.file.read",
                    "description": "Download a file by its SHA-256.",
                    "x-agent": {"confirm": False, "tool": True, "save": True},
                    "x-permission": "files.view",
                    "parameters": item_params,
                },
                "delete": {
                    "operationId": "files.file.delete",
                    "description": "Delete a file you first uploaded.",
                    "x-agent": {"confirm": True, "tool": True, "save": True},
                    "x-permission": "files.delete",
                    "parameters": item_params,
                },
            },
            "/api/agent/model/v1/chat/completions": {
                "post": {
                    "operationId": "agent.model.chat_completion",
                    "description": "Chat with a model.",
                    "x-agent": {"confirm": False, "tool": False, "save": True},
                    "x-permission": "agent.model.use",
                }
            },
        }
        if self.version == "v2":
            files_path["get"] = {
                "operationId": "files.file.list",
                "description": "List files.",
                "x-agent": {"confirm": False, "tool": True, "save": True},
                "x-permission": "files.view",
            }
        paths.update(self.extra_paths)
        return {"openapi": "3.1.0", "info": {"title": "garden", "version": "1"}, "paths": paths}


def _boundary(content_type: str) -> bytes | None:
    match = re.search(r'boundary="?([^";]+)"?', content_type)
    return match.group(1).encode() if match else None


def _header_param(headers: str, key: str) -> str | None:
    match = re.search(rf'\b{key}="([^"]*)"', headers)
    return match.group(1) if match else None


class _Handler(BaseHTTPRequestHandler):
    fake: FakePortal
    # The status of the last answer, so an upload records the gate's answer (428, 403 or 200).
    sent_status: int = 0

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(
        self,
        status: int,
        body: Any = None,
        *,
        headers: dict[str, str] | None = None,
        problem: bool = False,
    ) -> None:
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        self.sent_status = status
        self.send_response(status)
        self.send_header(
            "Content-Type", "application/problem+json" if problem else "application/json"
        )
        if not self.fake.omit_contract_header:
            self.send_header("X-Garden-Contract-Version", self.fake.version)
        self.send_header("X-Garden-Min-CLI-Version", self.fake.min_cli)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _problem(self, status: int, title: str, **extra: Any) -> None:
        code = extra.pop("code", HTTPStatus(status).name.lower())
        self._send(status, {"title": title, "status": status, "code": code, **extra}, problem=True)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b""
        return json.loads(raw) if raw else {}

    def _bearer_ok(self) -> bool:
        accepted = {f"Bearer {token}" for token in (GOOD_TOKEN, *self.fake.extra_tokens)}
        return self.headers.get("Authorization") in accepted

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        if parts.path == "/api/health":
            self._send(200, {"status": "ok"})
            return
        if parts.path == "/api/openapi.json":
            self.fake.contract_fetches += 1
            if self.fake.contract_down:
                self._problem(503, "Service Unavailable")
                return
            self._send(200, self.fake.contract())
            return
        if parts.path == "/api/agent/manifest":
            self._send(200, self._manifest())
            return
        if parts.path.startswith("/api/agent/downloads/"):
            self._download(parts.path.rsplit("/", 1)[1])
            return
        if parts.path == "/api/agent/cli/authorize":
            self._authorize(parse_qs(parts.query))
            return
        if not self._bearer_ok():
            self._problem(401, "Unauthorized")
            return
        if parts.path.startswith("/api/agent/my-confirmations/"):
            confirmation_id = parts.path.rsplit("/", 1)[1]
            status = self.fake.answer(confirmation_id)
            meta = self.fake.confirmation_meta.get(confirmation_id, {})
            payload: dict[str, Any] = {
                "id": confirmation_id,
                "operation": meta.get("operation", "files.file.delete"),
                "status": status,
                "expires_at": meta.get("expires_at", ""),
            }
            if confirmation_id in self.fake.confirmation_results:
                payload["result"] = self.fake.confirmation_results[confirmation_id]
            self._send(200, payload)
            return
        if self._extra_route("GET", parts.path):
            return
        if parts.path == "/api/agent/model/v1/models":
            self._send(
                200,
                {
                    "object": "list",
                    "data": [{"id": "deepseek-v4-flash", "object": "model", "owned_by": "garden"}],
                    "default": self.fake.model_default,
                },
            )
            return
        if parts.path == "/api/users/me":
            self.fake.me_reads += 1
            self._send(
                200,
                {
                    "name": self.fake.name,
                    "email": "marcus.lee@fernhill.example",
                    "permissions": sorted(self.fake.permissions),
                },
            )
            return
        if parts.path.startswith("/api/files/"):
            sha = parts.path.rsplit("/", 1)[1]
            if "files.view" not in self.fake.permissions:
                self._problem(403, "Forbidden")
                return
            if sha in self.fake.files:
                self._file(*self.fake.files[sha])
                return
            self._send(200, {"sha256": sha})
            return
        self._problem(404, "Not Found")

    def _file(self, headers: dict[str, str], data: bytes) -> None:
        self.send_response(200)
        self.send_header("X-Garden-Contract-Version", self.fake.version)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/agent/cli/token":
            self._problem(405, "Method Not Allowed")
            return
        if path == "/api/agent/cli/approvals":
            self._create_login(self._body())
            return
        if path == "/api/files":
            self._upload(path, "files.upload", 200)
            return
        batch = BATCH_UPLOAD.fullmatch(path)
        if batch is not None:
            self._upload(path, "knowledge.batch.prepare", 201)
            return
        if self._extra_route("POST", path):
            return
        self._problem(404, "Not Found")

    def _extra_route(self, method: str, path: str) -> bool:
        """A route a test added to the contract. It answers with what it received, so the test can
        see the method, the path parameters and the JSON body the CLI or MCP server sent."""
        for template, operations in self.fake.extra_paths.items():
            if method.lower() not in operations:
                continue
            pattern = re.sub(r"\{[^}]+\}", "[^/]+", template)
            if re.fullmatch(pattern, path) is None:
                continue
            body = self._body() if method == "POST" else {}
            echo = {"method": method, "path": path, "body": body}
            self.fake.extra_calls.append(f"{method} {path}")
            status = self.fake.extra_statuses.get(path, 200)
            self._send(status, self.fake.extra_replies.get(path, echo), problem=status >= 400)
            return True
        return False

    def _upload(self, route: str, permission: str, status: int) -> None:
        """Accepts a multipart upload the way the portal does: the same gate, and the file kept."""
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw: bytes = self.rfile.read(length) if length else b""
        if not self._bearer_ok():
            self._problem(401, "Unauthorized")
            return
        if permission not in self.fake.permissions:
            self._problem(403, "Forbidden")
            return
        boundary = _boundary(self.headers.get("Content-Type", ""))
        if boundary is None:
            self._problem(422, "Validation failed", detail="The body is not multipart.")
            return
        file_part: tuple[str, str, str, bytes] | None = None
        texts: dict[str, str] = {}
        for chunk in raw.split(b"--" + boundary):
            if not chunk.strip() or chunk.startswith(b"--"):
                continue
            part_head, _, part_body = chunk.removeprefix(b"\r\n").partition(b"\r\n\r\n")
            part_body = part_body.removesuffix(b"\r\n")
            headers = part_head.decode("utf-8")
            name = _header_param(headers, "name") or ""
            filename = _header_param(headers, "filename")
            type_match = re.search(r"Content-Type: (\S+)", headers)
            content_type = type_match.group(1) if type_match else "text/plain"
            if filename is not None:
                file_part = (name, filename, content_type, part_body)
            else:
                texts[name] = part_body.decode("utf-8")
        if file_part is None:
            self._problem(
                422, "Validation failed", errors=[{"field": "file", "message": "Missing"}]
            )
            return
        # The contract's translation_group has maxLength 200, and the portal says so field by field.
        if len(texts.get("translation_group", "")) > 200:
            self._problem(
                422,
                "Validation failed",
                errors=[{"field": "translation_group", "message": "Too long."}],
            )
            return
        field_name, filename, content_type, data = file_part
        upload = Upload(
            route=route,
            status=0,
            field=field_name,
            filename=filename,
            content_type=content_type,
            data=data,
            fields=texts,
        )
        self.fake.uploads.append(upload)
        digest = hashlib.sha256(data).hexdigest()
        if route == "/api/files":
            body: dict[str, Any] = {
                "sha256": digest,
                "size_bytes": len(data),
                "content_type": content_type,
                "url": f"/api/files/{digest}",
            }
        else:
            body = {"batch_id": route.split("/")[4], "name": filename, "sha256": digest}
        if self.fake.gate_uploads and not self._confirmed(
            operation="files.file.upload",
            action=lambda: (
                self.fake.uploads.append(
                    Upload(
                        route=route,
                        status=status,
                        field=field_name,
                        filename=filename,
                        content_type=content_type,
                        data=data,
                        fields=texts,
                    )
                )
                or status,
                body,
            ),
        ):
            upload.status = self.sent_status
            return
        upload.status = status
        self._send(status, body)

    def do_DELETE(self) -> None:
        if not self._bearer_ok():
            self._problem(401, "Unauthorized")
            return
        path = urlsplit(self.path).path
        if path == "/api/agent/cli/token":
            self.fake.logouts.append(self.headers.get("Authorization", "").removeprefix("Bearer "))
            self._send(204)
            return
        if not path.startswith("/api/files/"):
            self._problem(404, "Not Found")
            return
        if "files.delete" not in self.fake.permissions:
            self._problem(403, "Forbidden")
            return
        sha = path.rsplit("/", 1)[1]
        if not self._confirmed(
            operation="files.file.delete",
            action=lambda: (self.fake.deleted.append(sha) or 204, None),
        ):
            return
        self.fake.deleted.append(sha)
        self._send(204)

    def _confirmed(
        self,
        *,
        operation: str = "files.file.delete",
        action: Callable[[], tuple[int, Any]] | None = None,
    ) -> bool:
        """The gate for a critical action. Without an approved confirmation it answers 428 and
        stores the action to run on approval (ADR 0037)."""
        presented = self.headers.get(CONFIRMATION_HEADER)
        if presented is None:
            confirmation_id = f"conf-{len(self.fake.confirmations) + 1}"
            self.fake.confirmations[confirmation_id] = "pending"
            expires_at = datetime.now(UTC) + timedelta(seconds=self.fake.expires_in_seconds)
            if self.fake.naive_confirmation_expiry:
                expires_at = expires_at.replace(tzinfo=None)
            self.fake.confirmation_meta[confirmation_id] = {
                "operation": operation,
                "expires_at": expires_at.isoformat(),
            }
            if action is not None:
                self.fake.confirmation_actions[confirmation_id] = action
            self._problem(
                428,
                "Confirmation Required",
                detail="The person must approve this action in the browser first.",
                confirmation_id=confirmation_id,
                confirmation_url=f"{self.fake.url}/agent/confirmations/{confirmation_id}",
                expires_at=expires_at.isoformat(),
            )
            return False
        self.fake.retries.append(presented)
        if self.fake.confirmations.get(presented) != "approved":
            self._problem(403, "Forbidden", detail="This confirmation is not approved.")
            return False
        self.fake.confirmations[presented] = "used"
        return True

    def _manifest(self) -> dict[str, Any]:
        return {
            "artifacts": {
                name: {
                    "url": f"/api/agent/downloads/{name}",
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "size_bytes": len(raw),
                }
                for name, raw in self.fake.downloads.items()
            }
        }

    def _download(self, name: str) -> None:
        raw = self.fake.downloads.get(name)
        if raw is None:
            self._problem(404, "Not Found")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorize(self, query: dict[str, list[str]]) -> None:
        redirect_uri = query.get("redirect_uri", [""])[0]
        if not redirect_uri.startswith("http://127.0.0.1:"):
            self._problem(403, "Forbidden")
            return
        code = f"code-{len(self.fake.authorizations) + 1}"
        challenge = query["code_challenge"][0]
        nonce = query["nonce"][0]
        self.fake.authorizations[code] = (challenge, nonce)
        state = query["state"][0]
        # The identity provider approves at once here, so the browser lands on the listener.
        location = f"{redirect_uri}?code={code}&state={state}"
        self._send(302, headers={"Location": location})

    def _create_login(self, body: dict[str, Any]) -> None:
        code = str(body.get("code", ""))
        known = self.fake.authorizations.get(code)
        if known is None:
            self._problem(401, "Unauthorized", detail="The sign-in code is not valid.")
            return
        challenge, nonce = known
        verifier = str(body.get("code_verifier", ""))
        computed = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        if computed != challenge or body.get("nonce") != nonce:
            self._problem(401, "Unauthorized", detail="The PKCE verifier or nonce does not match.")
            return
        del self.fake.authorizations[code]
        self.fake.logins.append(body)
        self._send(201, {"id": f"login-{len(self.fake.logins)}", "token": GOOD_TOKEN})
