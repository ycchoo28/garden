"""`agent_confirmation_wait`: the MCP tool that waits for a browser approval (ADR 0037).

A critical call answers at once with its approval link, because the person can only see what the
agent writes: dsh shows nothing a server sends while a call is running. The agent writes the link,
then calls this tool, which polls the confirmation as the commands do and returns the decision and
the action's stored result. The link is the tool's only argument, so a client that shows a running
call's arguments shows the link too.

One call waits no longer than the client allows. `GARDEN_APPROVAL_WAIT_SECONDS` names that limit;
`garden dsh` writes it into dsh's patch together with dsh's own tool timeout. When the limit passes
first, the answer says `pending`, and the agent calls again.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from garden.engine import ApprovalDecision, Engine

WAIT_TOOL = "agent_confirmation_wait"
# The wait is offered to whoever may read a confirmation.
READ_TOOL = "agent_confirmation_read"
APPROVAL_WAIT_ENV = "GARDEN_APPROVAL_WAIT_SECONDS"
# MCP clients, dsh among them, give up on a tool call after 60 seconds unless told otherwise.
DEFAULT_CLIENT_WAIT_SECONDS = 50.0
# A client that asked for progress hears from a waiting call this often at most.
PROGRESS_SECONDS = 5.0
READ_ONLY_HINTS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


class WaitCancelled(Exception):
    """The client cancelled the waiting request, or closed the connection. It gets no reply."""


@dataclass
class Waiting:
    """What one `tools/call` needs to wait: its time limit, its cancel signal and, when the client
    asked for progress, the way to send it."""

    seconds: float = DEFAULT_CLIENT_WAIT_SECONDS
    cancelled: threading.Event = field(default_factory=threading.Event)
    send: Callable[[dict[str, Any]], None] | None = None

    def pause(self, seconds: float) -> None:
        if self.cancelled.wait(seconds):
            raise WaitCancelled


def wait_seconds(environ: Mapping[str, str]) -> float:
    """The longest one wait may take, from `GARDEN_APPROVAL_WAIT_SECONDS`."""
    try:
        seconds = float(environ.get(APPROVAL_WAIT_ENV, ""))
    except ValueError:
        return DEFAULT_CLIENT_WAIT_SECONDS
    return seconds if 0 < seconds < float("inf") else DEFAULT_CLIENT_WAIT_SECONDS


def describe_wait() -> dict[str, Any]:
    return {
        "name": WAIT_TOOL,
        "description": (
            "Wait for the person's decision on a browser approval, and return it with the "
            "action's result. Use it right after a tool answers confirmation_required: first "
            "write the approval link to the person, then call this in the same turn."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "approve_url": {
                    "type": "string",
                    "description": "The approve_url exactly as the tool returned it.",
                }
            },
            "required": ["approve_url"],
            "additionalProperties": False,
        },
        "annotations": {"title": "Wait for a browser approval", **READ_ONLY_HINTS},
    }


def wait(
    engine: Engine,
    approve_url: str,
    waiting: Waiting,
    *,
    progress_token: str | int | None = None,
    clock: Callable[[], float],
) -> dict[str, Any]:
    """Wait for the decision, and return what the agent reads. Raises `WaitCancelled`, and the
    engine's `GardenError` for a rejection, an expiry or a failed action."""
    sent = 0
    next_progress = clock()

    def report(_: dict[str, Any]) -> None:
        nonlocal sent, next_progress
        if progress_token is None or waiting.send is None or clock() < next_progress:
            return
        sent += 1
        next_progress = clock() + PROGRESS_SECONDS
        waiting.send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {
                    "progressToken": progress_token,
                    "progress": sent,
                    "message": f"Waiting for approval in the browser: {approve_url}",
                },
            }
        )

    if waiting.cancelled.is_set():
        raise WaitCancelled
    decision = engine.wait_for_decision(
        approve_url, seconds=waiting.seconds, pause=waiting.pause, on_waiting=report
    )
    if waiting.cancelled.is_set():
        raise WaitCancelled
    return _answer(decision, approve_url)


def _answer(decision: ApprovalDecision, approve_url: str) -> dict[str, Any]:
    answer: dict[str, Any] = {
        "approval": "pending" if decision.state == "pending" else "approved",
        "ran": decision.state == "ran",
        "confirmation_id": decision.confirmation_id,
        "operation": decision.operation,
    }
    if decision.state == "ran":
        answer["result"] = decision.result
        answer["instruction"] = (
            "The person approved and the action ran. Continue the task and report from this "
            "result. Do not call the action again."
        )
    else:
        answer["approve_url"] = approve_url
        answer["expires_at"] = decision.expires_at
        answer["instruction"] = (
            f"There is no result yet. Call {WAIT_TOOL} again now with the same approve_url. "
            "Do not end your turn or ask the person to tell you."
        )
    return answer
