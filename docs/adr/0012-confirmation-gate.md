# 0012. Confirmation gate

Status: Accepted, 2026-11-03.
Extended by [ADR 0032](0032-agents-can-do-everything-the-screens-do.md) (rule 14), which widens `confirm=True` to lifecycle-ending, overwriting, bulk and messaging operations.
Amended by [ADR 0037](0037-stored-request-approval-and-confirmation-wait.md).

## Context

An agent acting for a person should not be able to do something critical on its own.

## Decision

A route marked as critical, when an agent calls it, returns 428 Precondition Required with a confirmation id and a browser URL.
The person approves the confirmation in the browser, and the agent retries with the `X-Garden-Confirmation` header.
A confirmation is bound to the person, the agent login, the operation and a digest of the request, and it expires after ten minutes.
Each confirmation works once.
Only people hold `agent.confirmations.decide`, and agents never do.
The route asks for the confirmation only after the sign-in, the permission and the request's own schema have passed.

## Consequences

- An invalid request answers 401, 403 or 422 at once, creates no confirmation and never reaches the person.
- A rule that needs the records, such as a stale version or an unknown id, is still checked only when the approved request runs.
- Each critical handler awaits its gate first, and tests over every critical route hold that.
- A retry with a changed request is refused, because the digest no longer matches.
- Browser requests pass the gate without a confirmation.
- The approval page at `/agent/confirmations/<id>` shows the request, and the person approves or declines it there.
- The decision API stays available for other clients, and it is not open to agents.
