# Designing routes for agents

A person can use Garden through the screens or through an agent that calls the API with an Agent login.
[ADR 0032](adr/0032-agents-can-do-everything-the-screens-do.md) decides that an agent can do everything the screens do.
This page explains each of its rules: the failure it prevents, an example, what to build and how to check it.
Read it before designing a feature's routes, and use the checklist in [code patterns](code-patterns.md#routes-agents-can-use) in review.

## How an agent reaches the API

- The `garden` command and its MCP server offer one tool per operation, built from the contract, for the operations the person's permissions allow ([ADR 0023](adr/0023-cli-discovery-and-mcp.md)).
- Agents reaching Garden only through MCP never see the `SKILL.md` guides, so operation descriptions in `op(...)` must carry the domain rules a caller needs (such as currency `USD`, sign conventions, person-only steps and whether an action is final).
- An agent learns a result's shape from the response model before it calls: MCP `outputSchema` (object results only, protocol 2025-06-18) and one "Returns ..." line in `--help` and in a paged tool's description. An operation with two success responses gets neither.
- A critical operation (`confirm=True`) waits for the person to confirm it in the browser ([ADR 0012](adr/0012-confirmation-gate.md)).
- Every save from an Agent login counts against a save limit, except operations marked `save=False`.
- An agent holds only the permissions marked `agent_allowed` ([ADR 0022](adr/0022-agent-login-permissions.md)), so a person-only act stays with the person.

So an agent can call anything.
What it cannot do is click, look at a screen, or remember state that lives only in a browser tab.

## Questions to ask before building a screen

- Can an agent get the same answer from the API without downloading a file?
- Is there a value here that only an import, a grid or a wizard can set?
- Does each row the person acts on have an id an agent can name?
- Does the screen compute something the server does not return?
- After a status change, such as a month close, can the same work still be reached?
- Would an agent need many calls for what the screen does in one go?
- If an agent repeats this call after a timeout, what happens?
- Is there an obvious next step after this operation, and does the server say what it is?

## The rules, one by one

### 1. Parity: the API returns and does what the screen does

**Breaks when** the screen computes a business value, such as a total, a flag or a difference, from raw data.
An agent then has to recompute it and may get it wrong.
**Example:** the variance, budget minus actual spend, for a department, month and category.
**Build:** compute it in the service and return it as a field.
The screen shows the field.
**Check:** search the screen's code for arithmetic or business conditions on API data.

### 2. Every value an import writes can be set without a file

**Breaks when** a value has no route except the import.
An agent has to build a spreadsheet in the template's format to fix one number.
**Example:** if budget lines came from a spreadsheet upload, one line still needs its own replace operation.
**Build:** a normal operation, or a batch operation, beside the import.
A value that only a file may set is a deliberate read-only record, and the module's spec says so.
**Check:** for each column an import writes, find the operation that writes it.

### 3. Every file export has a JSON read

**Breaks when** a result exists only as a spreadsheet or a PDF.
An agent has to download and parse a file to answer "which categories went over budget in October?".
**Build:** a JSON read of the same rows and an export that renders that read.
**Check:** the export and the JSON read share one service method.

### 4. Visibility is enforced on the server

**Breaks when** a screen hides a column or a department that the API still returns.
An agent acting for that person sees the hidden data.
**Example:** a person's data scope limits which departments they may see.
**Build:** filter and shape the response by permission and data scope in the service and the repository.
**Check:** a test that calls the route as each role and asserts which rows and fields come back.

### 5. Imports are staged on the server

**Breaks when** the preview, the fixes and the confirm step live in the browser.
An agent cannot resolve an unknown value or accept a warning, because there is nothing to call.
**Build:**

1. Upload the file and get a staged result with an id, a summary and its issues as JSON.
2. Resolve each issue with its own operation.
3. Apply the staged result by its id.

Applying records a digest of what was read and refuses with `staged_result_changed` if it no longer matches, as knowledge batches do ([ADR 0025](adr/0025-batch-approval-and-undo.md)).
Applying the same staged result again changes nothing.
The summary reports how many records each kind of change touches.
**Check:** an API test that runs the whole import with no browser.

### 6. Every actionable row has a stable id

**Breaks when** a row is derived, such as one row per empty slot in a plan, and has no id.
An agent cannot say "change this row".
**Build:** store derived rows the person can edit, or give them a deterministic key that survives a re-read, such as department, year-month and category.
**Check:** read the rows twice and edit one by its key.

### 7. Everything is reachable by id

**Breaks when** a route accepts only an alias that changes meaning, such as "the open month", and the work continues after the status changes.
**Build:** every route takes an id or a natural key, a list finds it, and aliases stay a convenience.
**Check:** run the after-close workflow with ids only.

### 8. Filters on the keys people use

**Breaks when** a list can only be searched by uuid.
People ask for "Design's meals budget for 2026-10".
**Build:** filters on department, year-month, category, person and other natural keys, applied before the limit.
**Check:** the agent's instructions find rows by those keys.

### 9. Batch operations with a dry run

**Breaks when** a grid edits forty rows at once and the API edits only one.
Forty calls hit the save limit, and a failure halfway leaves half the rows changed.
**Example:** replacing a department's budget lines for a whole year.
**Build:** a batch operation with `dry_run`.
A real run saves every row or none, and the answer lists every row's errors.
**Check:** a test where one bad row refuses the whole batch.

### 10. Creates are idempotent

**Breaks when** an agent retries a create after a timeout and makes a duplicate.
**Example:** submitting the same claim twice.
**Build:** key the create on a natural key, or accept a client-supplied idempotency key.
**Check:** a test that sends the same create twice and finds one record.

### 11. A stale write says what is current

**Breaks when** the 409 says only "reload".
A screen can reload, but an agent has to guess what changed.
**Build:** the 409 problem carries the current version and value, or a link to read them ([ADR 0007](adr/0007-optimistic-locking.md)).
**Check:** a test that writes with an old version and reads the current value from the problem.

### 12. Derived values point to their source

**Breaks when** an agent tries to set a value the server derives, and gets a bare refusal.
**Example:** actual spend comes from approved claim lines.
**Build:** refuse the edit with a problem that names the source to change, and return where each derived value came from.
**Check:** a test that edits a derived value and asserts the problem's `code` and pointer.

### 13. Errors an agent can act on

**Breaks when** an error is a toast written for a screen, or a code only the frontend knows.
**Build:** a problem document ([ADR 0009](adr/0009-problem-json-errors.md)) with a stable snake_case `code` member passed as a literal on every `ProblemError` raise, the field path in `errors`, and what to do next in `detail`.
Framework errors receive `validation_failed` or the HTTP status name (such as `not_found`), and the CLI and MCP tool errors surface `code` beside the title.
`staged_result_changed` is an example.
The screen shows the server's text.
**Check:** `backend/tests/architecture/test_agent_rules.py` verifies the `Problem` schema and every raise site (zero legacy gaps remain), and no error text is written in the frontend for a server rule.

### 14. Confirm the wide or final actions

**Breaks when** an agent closes something, overwrites other people's work, or changes many records without asking.
**Example:** a month close never reverts ([ADR 0019](adr/0019-month-close.md)).
**Build:** `confirm=True` on an operation that ends a lifecycle stage, overwrites other people's changes, changes many records in one call, or sends people a message (including person-only critical operations such as `knowledge.document.erase`).
Its dry run or staged result reports how many records it will change.
**Check:** the contract marks the operation as critical, and `backend/tests/architecture/test_agent_rules.py` checks critical verbs.

### 15. History, and undo where practical

**Breaks when** an agent cannot check what it changed or put it back.
**Build:** an audit event for every change, with who, when, before, after and whether an agent made it ([ADR 0008](adr/0008-audit-in-the-same-transaction.md)), and a read that shows it.
Where undo is practical, it is an operation, as a batch undo is.
**Check:** the agent's instructions show how to read the change back.

### 16. Explicit periods

**Breaks when** a period exists only as a label, such as "Oct", or a date's meaning depends on time zone.
**Build:** machine values, such as a year-month `2026-10`, with any label beside them.
**Check:** no route takes or returns a period only as display text.

### 17. Long work runs as a job

**Breaks when** long work, such as embedding a large batch, runs inside the request and times out for the agent.
**Build:** a job with status and result operations that are tools.
**Check:** the agent's instructions show how to wait for the job.

### 18. Ship the instructions and an eval with the workflow

**Breaks when** a workflow exists in the API but nothing tells an agent how to use it, or no agent has tried it.
**Build:** update the agent's instructions for the workflow in the same change, and add at least one eval task for a new workflow ([ADR 0029](adr/0029-own-agent-eval-system.md)).
**Check:** the eval runs.

### 19. Next steps come from the server

**Breaks when** a screen decides the next step itself, so the logic lives in the browser and an agent gets no guidance.
It also breaks when an agent treats a suggested step as an order and runs a chain the person did not ask for.
**Example:** after a knowledge batch is prepared, the obvious next step is to ask for its approval.
**Build:** return `next_steps` from the record and from each operation that moves it, as [ADR 0033](adr/0033-next-steps-come-from-the-server.md) describes.
Each step has `kind`, `operation`, `arguments`, `label`, `reason`, `critical`, `person_only` and `needs`.
Compute it in the service, leave out steps the person may not take, mark the ones an Agent login may not take as `person_only`, and write `label` and `reason` from templates with no stored data in them.
The screen shows it as a dialog or a card ([docs/ui.md](ui.md#offer-the-next-step)), and the basics skill tells agents to offer a step rather than run it.
**Check:** an API test asserts `next_steps` after each operation in the chain, and an eval task checks that the agent offers a step outside the request without running it.
