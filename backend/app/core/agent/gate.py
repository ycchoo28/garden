"""Route dependency that puts a critical route behind the gate. Browser requests pass through.

The dependency only hands the handler its gate. The handler awaits it first, so FastAPI has by then
checked the sign-in, the permission and the whole request.
"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Annotated

from fastapi import Depends, Request, params

from app.core.agent.service import ConfirmationService, get_confirmation_service
from app.core.users import CurrentPerson, current_person
from app.shared.request_login import VIA_AGENT, current_request_login

CONFIRMATION_HEADER = "X-Garden-Confirmation"
ConfirmAction = Callable[[], Awaitable[None]]


def confirm_agent_action(operation: str) -> params.Depends:
    """Route dependency. An agent must send an approved confirmation id with the same request.

    Declare it as a handler parameter of type `ConfirmAction` and await it before anything else.
    """

    async def provide(
        request: Request,
        person: Annotated[CurrentPerson, Depends(current_person)],
        service: Annotated[ConfirmationService, Depends(get_confirmation_service)],
    ) -> ConfirmAction:
        async def confirm() -> None:
            login = current_request_login.get()
            if login is None or login.via != VIA_AGENT:
                return
            approved = await service.require_approval(
                person_id=person.id,
                login=login,
                operation=operation,
                method=request.method,
                target=request.url.path,
                body=await request.body(),
                confirmation_id=request.headers.get(CONFIRMATION_HEADER),
            )
            # The audit row for the change names the approval that let it run.
            _ = current_request_login.set(
                replace(
                    login,
                    confirmation_id=str(approved.id),
                    confirmed_at=approved.decided_at,
                )
            )

        return confirm

    return Depends(provide)
