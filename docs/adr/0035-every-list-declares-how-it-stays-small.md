# 0035. Every list in a response declares how it stays small

Status: Accepted, 2026-12-09.

## Context

Garden had no rule for when a list must be sent in pages.
Lists that grow with people or with time returned every row, so responses and agent tool results grew without bound, and a model can miss rows in a long result without noticing.

A cursor alone is not enough: it suits a feed or a program that reads every row, while a person on an admin screen wants page numbers, a total and a jump to a page.
Saying only "this list is paged" also leaves the facts that matter unchecked: why it grows, whether its order is complete, and whether the database can serve it.

## Decision

Ask one question of each list: can it get too big to send in one go, and if so, what do we do?
Take the first answer that fits.

1. An outside standard fixes its shape: `External`.
2. It is useless unless complete: `Export`.
3. It never gets big: `Bounded`, with a cap and the code rule or business fact that keeps it so.
4. Otherwise: `Paged`.

- Every list in a success response, nested ones too, is declared at its path with `op(..., collections=...)`, and the contract publishes the declaration as `x-collections`.
- The response refuses a list over its `Bounded` cap and never cuts it short.
- A `Paged` list declares its table, whether it grows with people or with time, its sort ending in a unique column, the index that matches the sort or the required filter that makes one unnecessary, its mode, whether it counts a total, and its page size.
- Offset is the default mode.
  A cursor needs a written reason.
- The answer is `items`, `total`, `offset` and `next`.
- A cursor is bound to the operation, the sort and the filters, and carries no authority.
- Architecture tests read the contract and the model indexes, so no database is needed.
- Bodies the contract cannot describe carry an exception with a reason.
- The lists that existed before the rule are in an inventory that only shrinks.
- One test helper walks a paged endpoint and proves that every row comes back exactly once.
- Agents read the mode in the tool description, and a partial result says so beside the data.

We call the first label `External`, not `Protocol`, because Python already has `typing.Protocol`.
The declaration names its table, so that the tie-breaker and the index can be checked against that table's model.

## Consequences

A new list cannot ship without an answer, and a declaration that stops being true fails a check.
The tests prove that a named index matches the sort, not that Postgres uses it.
An offset-paged list can shift while it is read, so a reader checks `total` and starts again when it changed.
Offsets stop at a maximum (`next` becomes `null` rather than pointing past it), and a list that must be read past it needs a filter or a cursor.
The older lists stay unpaged until each is declared.
[The code patterns](../code-patterns.md#lists) explain how to declare one.
