# 0032. Agents can do everything the screens do

Status: Accepted, 2026-12-02.

## Context

A person can work through the screens, or through an agent that calls the API with an Agent login ([ADR 0022](0022-agent-login-permissions.md)).
The `garden` command and its MCP server build their tools from the contract, so an agent can call every operation the person may call ([ADR 0023](0023-cli-discovery-and-mcp.md)).
The plumbing is therefore not the risk.
The risk is a design that keeps logic in the browser, so a feature works by clicking and fails through an agent.

A design review of a headcount planning feature, in a portal built on these patterns, found these cases:

- A value that only a spreadsheet import could set, so an agent had to build a file to correct one number.
- An import whose preview and fixes lived in the browser, so an agent could not resolve an unknown value before applying.
- Rows with no id, such as an empty seat in a plan, so an agent could not say which row to change.
- Results that existed only as a spreadsheet download, so an agent had to parse a file to answer a question.
- An alias for "the open round" that stopped working once the round closed, while people kept editing the closed round.
- Forty small edits that a grid makes in one go, which hit the agent's save limit as forty calls.
- Numbers the screen computed from raw data, which an agent would have to recompute.

Each works on a screen and breaks for an agent.
They are general patterns, so they are decided here once for every module.

## Decision

Every new or changed route follows these rules.
[docs/agent-api.md](../agent-api.md) explains each rule with the failure it prevents and an example.

### Parity

1. Anything a screen shows or does, the API returns or does.
   Business values, such as a variance, are computed on the server and returned as fields; a screen never computes them.
2. Every value an import writes can also be set with a normal operation.
   A value that only a file may set is a deliberate read-only record, and the module's spec says so.
3. Every file export has a JSON read with the same content, and the file is a rendering of that read.
4. Field visibility and data scope are enforced on the server.
   A screen never hides data that the API returns, so an agent sees exactly what the person may see.

### Imports

5. Imports are staged on the server: upload the file, get a staged result with an id and its issues as JSON, resolve each issue through the API, then apply the staged result by its id.
   Applying records a digest and refuses with `staged_result_changed` when the staged result changed since it was read, as knowledge batches do ([ADR 0025](0025-batch-approval-and-undo.md)).
   Applying the same staged result again changes nothing.

### Addressing

6. Every row a person can act on has a stable id, including rows the server derives.
7. Everything is reachable by id.
   An alias such as "the open month" is a convenience, and work that continues after a status change stays reachable by id.
8. Lists take filters on the keys people use, such as a department, a year-month or a category, applied before the limit.

### Writes

9. A change to many rows has a batch operation with `dry_run`.
   A real run saves every row or none, and the answer lists every row's errors.
10. A create is idempotent, through a natural key or a client-supplied idempotency key, so a retry after a timeout does not make a duplicate.
11. A stale write answers 409 with the current version and value ([ADR 0007](0007-optimistic-locking.md)), so an agent can re-read and retry without guessing.
12. A derived value refuses an edit with a problem that names where to change it, and says where it came from.
    For example, actual spend comes from approved claim lines, so the problem points to the claim lines.
13. A problem document ([ADR 0009](0009-problem-json-errors.md)) carries a stable `code` member, the field path in `errors`, and what to do next in `detail`.
    A screen shows the server's text, so a person and an agent read the same message.

### Safety

14. Besides the routes already marked critical, `confirm=True` ([ADR 0012](0012-confirmation-gate.md)) covers an operation that:
    - ends a stage of a lifecycle, such as a month close ([ADR 0019](0019-month-close.md));
    - overwrites changes other people made;
    - changes many records in one call;
    - sends people a message.
    Its dry run or staged result reports how many records it will change, so the person sees the scale before confirming.
15. Every change can be read back with who, when, the value before and after, and whether an agent made it ([ADR 0008](0008-audit-in-the-same-transaction.md)).
    Where an undo is practical, it is an operation, as a batch undo is.

### Time and work

16. Periods are machine values, such as a year-month `2026-10`, with any display label beside them, never instead of them.
17. Work that can outlast a request runs as a job, with status and result operations that agents can call.

### Delivery

18. A change to an agent workflow updates the agent's instructions for it in the same change, and a new workflow gets at least one eval task ([ADR 0029](0029-own-agent-eval-system.md)).

## Consequences

A feature has more routes than its screens need on their own: a staged result, its issues and an apply step for each import, a batch operation next to the single edit, and a JSON read next to each export.
Screens get thinner, because they call the same routes and show the server's values and messages.
The rules apply to new and changed routes, and existing gaps close when a module is next changed.
[docs/code-patterns.md](../code-patterns.md#routes-agents-can-use) lists the rules as a review checklist.
Architecture tests in `backend/tests/architecture/test_agent_rules.py` (run in `just quick`) enforce the rules a test can see: JSON reads for exports, stored or staged uploads, versions on updates, `confirm=True` on critical verbs and a literal `code` on every problem.
Review holds the remaining rules that static tests cannot verify.
