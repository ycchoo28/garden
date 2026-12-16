"""Dispatch a claimed confirmation through the normal HTTP route, without network or credentials."""

from dataclasses import dataclass
from typing import Any

from httpx import URL, ASGITransport, AsyncClient
from starlette.types import ASGIApp, Receive, Scope, Send

from app.shared.request_login import CONFIRMED_REQUEST_KEY, ConfirmedRequest


@dataclass(frozen=True)
class ReplayOutcome:
    success: bool
    http_status: int
    body: Any


async def replay_request(
    app: ASGIApp,
    *,
    method: str,
    target: str,
    body: str,
    confirmed: ConfirmedRequest,
) -> ReplayOutcome:
    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        scope[CONFIRMED_REQUEST_KEY] = confirmed
        await app(scope, receive, send)

    # Set raw_path explicitly so URL joining cannot reinterpret a query or an encoded segment.
    url = URL("https://confirmation.internal", raw_path=target.encode("ascii"))
    async with AsyncClient(
        transport=ASGITransport(app=dispatch, raise_app_exceptions=False)
    ) as client:
        response = await client.request(
            method,
            url,
            content=body.encode("utf-8"),
            headers={"content-type": "application/json"} if body else None,
        )
    if response.status_code >= 500:
        payload: Any = {
            "detail": "The portal could not finish the action. Check before trying again."
        }
    else:
        payload = None
        if response.content:
            try:
                payload = response.json()
            except ValueError:
                payload = response.text
    return ReplayOutcome(
        success=response.is_success,
        http_status=response.status_code,
        body=payload,
    )
