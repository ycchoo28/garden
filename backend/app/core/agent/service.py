"""Confirmations: the rules of the gate and the service that a critical agent action waits on."""

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import Depends
from starlette.types import ASGIApp

from app.config import Settings, get_settings
from app.core.agent.models import Confirmation
from app.core.agent.replay import replay_request
from app.core.agent.repository import AgentRepository, get_agent_repository
from app.shared.clock import Clock, get_clock
from app.shared.errors import Conflict, Forbidden, NotFound, ProblemError, Unprocessable
from app.shared.ids import new_id
from app.shared.request_login import ConfirmedRequest, RequestLogin

LIFETIME = timedelta(minutes=10)
# The request body the person reads on the confirmation page is cut at this many characters.
SUMMARY_LIMIT = 2000


class ConfirmationRequired(ProblemError):
    """428: the person must approve first. The extensions say where to send them."""

    status = HTTPStatus.PRECONDITION_REQUIRED
    title = "Confirmation Required"


class ConfirmationStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    USED = "used"


@dataclass(frozen=True)
class ConfirmationResult:
    success: bool
    http_status: int
    body: Any = None


@dataclass(frozen=True)
class ConfirmationView:
    id: uuid.UUID
    operation: str
    method: str
    target: str
    summary: str | None
    status: ConfirmationStatus
    expires_at: datetime
    executed_at: datetime | None = None
    result: ConfirmationResult | None = None


def login_fingerprint(login: RequestLogin) -> str:
    """Ties a confirmation to the CLI login that asked for it, without storing the login itself."""
    created = login.created_at.isoformat() if login.created_at else ""
    return hashlib.sha256(f"{login.device or ''}|{created}".encode()).hexdigest()


def args_digest(*, operation: str, method: str, target: str, body: bytes) -> str:
    """A SHA-256 over the operation, method, target and canonical JSON body of the request."""
    try:
        parsed: object = json.loads(body) if body else None
    except json.JSONDecodeError as error:
        raise Unprocessable(
            "The request body must be JSON.", code="request_body_not_json"
        ) from error
    canonical = json.dumps(
        [operation, method, target, parsed], sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def request_summary(*, method: str, target: str, body: bytes) -> str:
    """The request as the person reads it: the method, the target and the JSON body, cut short."""
    try:
        pretty = json.dumps(json.loads(body), indent=2, ensure_ascii=False) if body else ""
    except json.JSONDecodeError:
        pretty = ""
    text = f"{method} {target}" + (f"\n{pretty}" if pretty else "")
    return text[:SUMMARY_LIMIT]


def status_of(row: Confirmation, now: datetime) -> ConfirmationStatus:
    if row.used_at is not None:
        return ConfirmationStatus.USED
    if row.approved is None:
        return ConfirmationStatus.EXPIRED if now > row.expires_at else ConfirmationStatus.PENDING
    if not row.approved:
        return ConfirmationStatus.REJECTED
    return ConfirmationStatus.EXPIRED if now > row.expires_at else ConfirmationStatus.APPROVED


class ConfirmationService:
    def __init__(self, repo: AgentRepository, clock: Clock, settings: Settings) -> None:
        self._repo = repo
        self._clock = clock
        self._settings = settings

    def _required(self, row: Confirmation) -> ConfirmationRequired:
        return ConfirmationRequired(
            detail="The person must approve this action in the browser first.",
            code="confirmation_required",
            extensions={
                "confirmation_id": str(row.id),
                "confirmation_url": (
                    f"{self._settings.public_url.rstrip('/')}/agent/confirmations/{row.id}"
                ),
                "expires_at": row.expires_at.isoformat(),
            },
        )

    async def require_approval(
        self,
        *,
        person_id: uuid.UUID,
        login: RequestLogin,
        operation: str,
        method: str,
        target: str,
        body: bytes,
        confirmed: ConfirmedRequest | None = None,
    ) -> None:
        """Pass only when replaying a claimed confirmation.

        Otherwise store the request and answer 428.
        """
        digest = args_digest(operation=operation, method=method, target=target, body=body)
        fingerprint = login_fingerprint(login)
        if confirmed is not None:
            if (
                confirmed.person_id != person_id
                or confirmed.login_fingerprint != fingerprint
                or confirmed.operation != operation
                or confirmed.digest != digest
            ):
                raise Forbidden(
                    "The stored request no longer matches this confirmation.",
                    code="confirmation_request_mismatch",
                )
            return

        try:
            stored_body = body.decode("utf-8") if body else ""
        except UnicodeDecodeError as error:
            raise Unprocessable(
                "The request body must be UTF-8 JSON.", code="request_body_not_json"
            ) from error
        now = self._clock.now()
        row = Confirmation(
            id=new_id(),
            person_id=person_id,
            cli_login_id=login.cli_login_id,
            login_fingerprint=fingerprint,
            operation=operation,
            method=method,
            target=target,
            args_digest=digest,
            created_at=now,
            expires_at=now + LIFETIME,
            decided_at=None,
            approved=None,
            used_at=None,
            request_summary=request_summary(method=method, target=target, body=body),
            request_body=stored_body,
        )
        self._repo.add(row)
        await self._repo.commit()
        raise self._required(row)

    async def _owned(self, confirmation_id: str, person_id: uuid.UUID) -> Confirmation:
        """The confirmation, only when the caller owns it. Otherwise it looks absent."""
        try:
            parsed = uuid.UUID(confirmation_id)
        except ValueError as error:
            raise NotFound(
                "No confirmation has that identifier.", code="confirmation_not_found"
            ) from error
        row = await self._repo.get_confirmation(parsed)
        if row is None or row.person_id != person_id:
            raise NotFound("No confirmation has that identifier.", code="confirmation_not_found")
        return row

    async def decide(
        self,
        *,
        confirmation_id: uuid.UUID,
        person_id: uuid.UUID,
        approve: bool,
        app: ASGIApp,
    ) -> ConfirmationView:
        row = await self._repo.get_confirmation_for_update(confirmation_id)
        if row is None or row.person_id != person_id:
            raise NotFound("No confirmation has that identifier.", code="confirmation_not_found")
        now = self._clock.now()
        if status_of(row, now) is not ConfirmationStatus.PENDING:
            raise Conflict(
                "This confirmation is no longer waiting for a decision.",
                code="confirmation_decided",
            )
        if not approve:
            row.decided_at = now
            row.approved = False
            row.request_body = None
            await self._repo.commit()
            return self._view(row, now)

        stored_body = row.request_body or ""
        row.decided_at = now
        row.approved = True
        row.used_at = now
        row.request_body = None
        await self._repo.commit()

        confirmed = ConfirmedRequest(
            confirmation_id=row.id,
            person_id=row.person_id,
            cli_login_id=row.cli_login_id,
            device=None,
            login_fingerprint=row.login_fingerprint,
            operation=row.operation,
            digest=row.args_digest,
            decided_at=now,
        )
        outcome = await replay_request(
            app,
            method=row.method,
            target=row.target,
            body=stored_body,
            confirmed=confirmed,
        )
        finished_at = self._clock.now()
        row.executed_at = finished_at
        row.result_status = outcome.http_status
        row.result_body = (
            json.dumps(outcome.body, ensure_ascii=False) if outcome.body is not None else None
        )
        await self._repo.commit()
        return self._view(row, finished_at)

    async def view(self, *, confirmation_id: uuid.UUID, person_id: uuid.UUID) -> ConfirmationView:
        row = await self._owned(str(confirmation_id), person_id)
        return self._view(row, self._clock.now())

    def _view(self, row: Confirmation, now: datetime) -> ConfirmationView:
        result: ConfirmationResult | None = None
        if row.result_status is not None:
            parsed_body: Any = None
            if row.result_body is not None:
                try:
                    parsed_body = json.loads(row.result_body)
                except ValueError:
                    parsed_body = row.result_body
            result = ConfirmationResult(
                success=200 <= row.result_status < 300,
                http_status=row.result_status,
                body=parsed_body,
            )
        return ConfirmationView(
            id=row.id,
            operation=row.operation,
            method=row.method,
            target=row.target,
            summary=row.request_summary,
            status=status_of(row, now),
            expires_at=row.expires_at,
            executed_at=row.executed_at,
            result=result,
        )


def get_confirmation_service(
    repo: Annotated[AgentRepository, Depends(get_agent_repository)],
    clock: Annotated[Clock, Depends(get_clock)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ConfirmationService:
    return ConfirmationService(repo, clock, settings)
