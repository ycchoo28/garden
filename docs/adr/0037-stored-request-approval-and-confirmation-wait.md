# 0037. Approving a confirmation runs the stored request, and MCP waits in a second tool call

Status: Accepted, 2026-12-15.
Amends [ADR 0012](0012-confirmation-gate.md).

## Context

Under [ADR 0012](0012-confirmation-gate.md), a critical agent call returned HTTP 428, the person approved it in the browser, and the agent retried the same request with `X-Garden-Confirmation`.
That design has two weaknesses for MCP clients:

- An MCP client can change arguments or drop the confirmation id when repeating a critical call, causing a digest mismatch or a new confirmation instead of running what the person approved.
- Blocking inside a single MCP tool call prevents clients like `dsh` from showing the approval link to the person before the call finishes, because `dsh` does not surface server log notifications or progress while a tool call is running.

## Decision

### Stored-request execution on approval

- When an agent calls a critical route, the portal creates a pending confirmation that stores the HTTP method, path and query, exact request body, request digest, and CLI login id, and answers HTTP 428 with `confirmation_id`, `confirmation_url` and `expires_at`.
  Every new critical call creates its own confirmation, even with identical arguments.
- When the person approves the confirmation in the browser (`POST /api/agent/my-confirmations/{id}/decision`), the portal locks and claims the confirmation row, clears the stored request body, and commits before dispatch so the confirmation can never be dispatched twice.
- The portal replays the stored request in-process through its normal ASGI route without browser credentials or a stored bearer token.
  The original CLI login must still be active (not revoked or expired), and its current permissions and data scope apply.
  Audit rows for the executed action carry the confirmation id and approval timestamp.
- The portal records the HTTP status and response payload (or error) on the confirmation and returns it in `GET /api/agent/my-confirmations/{id}` and `POST /api/agent/my-confirmations/{id}/decision`.
- Rejection and expiry never dispatch and clear any stored request body.
- Outstanding pending confirmations created before this change expire at migration because they have no stored request body.

### MCP `agent_confirmation_wait` tool

- A critical MCP tool call returns immediately with a `confirmation_required` payload containing `confirmation_id`, `approve_url`, `expires_at`, and an instruction to share `approve_url` with the person and then call `agent_confirmation_wait` in the same turn without repeating the critical tool call.
- `agent_confirmation_wait` is an MCP server tool offered whenever `agent_confirmation_read` is available.
  Its only argument is `approve_url`, so a client that displays running tool arguments shows the link even if the model wrote nothing first.
- `agent_confirmation_wait` polls the confirmation up to the confirmation's expiry or `GARDEN_APPROVAL_WAIT_SECONDS` (50 seconds by default), returning `pending` if the wait bound is reached first so the agent can call `agent_confirmation_wait` again.
  When the confirmation finishes, it returns the stored action's result; rejection, expiry, or a failed action are returned as tool errors.
- `agent_confirmation_wait` runs on a worker thread in stdio MCP so `notifications/cancelled` is handled promptly, and sends `notifications/progress` when the client provides a `progressToken`.
- `garden dsh` writes `toolCallTimeoutMs: 660000` and `GARDEN_APPROVAL_WAIT_SECONDS: "620"` into the `dsh` patch.
- The CLI continues to wait for the person's decision and prints the stored result rather than retrying with `X-Garden-Confirmation`.

## Consequences

- An MCP client cannot tamper with arguments between approval and execution, because the portal executes the exact request the person approved.
- The agent can show the approval link to the person and then wait for the outcome in the same turn without manual "I approved it" follow-ups.
- Cancelling a wait stops polling without cancelling the confirmation, which the person can still approve until it expires.
- Clients with a 60-second tool timeout work out of the box, at the cost of one model step per 50 seconds of waiting.
