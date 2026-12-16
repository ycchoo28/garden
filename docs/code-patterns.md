# Code patterns

This document shows the shape of the code in garden.
Copy these patterns when you add to a module, and read the matching ADR when you want the reason.

## Backend layers

Each module has four layers, and a request passes through them in this order: api, service, repository and models.

- **api** (`api.py`) declares routes. It names each route with `op(...)`, requires a permission with `require(...)`, and calls the service.
- **service** (`service.py`) holds the business rules. It never imports the ORM or the database session.
- **repository** (`repository.py`) is the only code that runs queries.
- **models** (`models.py`) declares the tables in the module's schema.

The discovered import graph in `scripts/check_backend_architecture.py` enforces these layers in `just backend-check`.
Core and Shared direction remain Import Linter contracts.
See [ADR 0027](adr/0027-architecture-enforcement.md) and the [enforcement map](architecture-review.md#enforcement-map) for checks, behavior tests and review responsibilities.

## A route

```python
@router.get(
    "/categories",
    response_model=SPEND_CATEGORIES.list_of(str),
    **op(
        "budgets.category.list",
        "List the spend categories that budget lines and claim lines use.",
        confirm=False,
        collections={"$": SPEND_CATEGORIES},
    ),
)
async def list_categories(
    _person: Annotated[CurrentPerson, require("budgets.category.read")],
) -> list[str]:
    return list(CATEGORIES)
```

A response that holds a list declares it, as [Lists](#lists) describes.
Every route needs both `op(...)` and a permission check, except the public routes that the architecture test lists.
The operation id follows `module.resource.verb`.
Put domain rules that an MCP-only agent needs (currency `USD`, sign conventions, person-only steps, finality) in the `op(...)` description, because agents reaching Garden through MCP do not see the `SKILL.md` files.

## Lists

Ask one question of every list in a response: **can it get too big to send in one go, and if so, what do we do?**
Take the first answer that fits ([ADR 0035](adr/0035-every-list-declares-how-it-stays-small.md)).

| Ask | Label | What happens | Example |
| --- | --- | --- | --- |
| Does an outside standard fix its shape? | `External(reason)` | Sent as the standard says. | The model list in the OpenAI shape (not declared yet). |
| Is it useless unless complete? | `Export(reason)` | Always whole. | Garden has none yet. |
| Does it never get big? | `Bounded(cap, reason)` | Sent whole, and refused when over the cap. | Spend categories. |
| Otherwise | `Paged(...)` | Sent in pages. | Audit events. |

Every list needs a declaration, including a list inside another record, such as `$.history[].steps`.
In the path, `$` is the body, `.name` a field, `[]` each item of a list and `{}` each value of a map.

### Bounded

The reason is a code rule or a stable business fact, such as a fixed list in the code or the number of departments.
Set the cap with headroom above today's real size, so ordinary growth never trips it.
Where the code itself fixes the size, the cap is that size.

```python
SPEND_CATEGORIES = Bounded(
    cap=len(CATEGORIES), reason="The categories are a fixed list in the code, CATEGORIES."
)
```

Use `response_model=SPEND_CATEGORIES.list_of(str)`, or the same call as the type of a field.
It writes the cap into the schema and fails the response when the list is longer, naming the declaration.
Then raise the cap or make the list `Paged`.

### Paged

```python
EVENTS = Paged(
    table="audit.event",
    growth="time",
    sort=("occurred_at desc", "id desc"),
    index="ix_event_occurred_at_id",
    mode=Cursor(reason="New events arrive at the top."),
)
```

The route answers `Page[Item]`: `items`, `total`, `offset` and `next`.
It takes `limit` (25 by default, 100 at most) with `offset` or `cursor`, using `limit_param()`, `offset_param()` and `cursor_param()`.
Filters combine with AND and apply before paging.
The repository reads `limit + 1` rows, and `offset_page` or `cursor_page` makes the answer.
`just new-module <name> --list` generates a working example with its test, and `core/audit/api.py` shows a cursor.
`modules/claims/drafting/api.py` shows offset paging with filters, and its screen shows page numbers.

**Growth** says why the list grows.

- `people`: one row for each person or thing the company adds, such as the people directory.
  It needs a filter so a person can find a row, and an exact total so they see how many match.
- `time`: rows keep arriving, such as audit events.
  It is sorted newest first and takes a date range as two filters named `<x>_from` and `<x>_to`.
  It may set `total="none"` when counting is not worth the cost.

**Offset or cursor** says how the reader asks for the next page.

- Offset means "skip this many rows".
  It gives page numbers and jumping to a page, so it is the default and fits admin screens.
  When a row is added or removed while someone reads, a row can be repeated or missed.
  The database steps over every skipped row, so offsets stop at `max_offset`, 10,000 by default.
  `next` never points past `max_offset` (so following `next` never ends in 422); on the last page before the cap, `next` is `null` and the agent's paging note tells it to narrow the filters.
  The agent reads the default page size from the contract's `limit` default, and the claims frontend ties its `MAX_OFFSET` to the generated offset maximum by test.
- Cursor means "continue after the last row I saw".
  Use it when new rows arrive at the top, or when a program must read every row once.
  It gives no page numbers.
  The token is opaque and only works with the same operation, sort and filters.
  Every sort column must be required (not null).

**The sort ends in a unique column**, usually `id`.
Without it, rows that tie, such as two people with one name, have no fixed order, and a page boundary between them can skip one and repeat the other.

**An index** is a sorted copy of some columns that lets the database read rows in order without sorting the whole table.
Name the index whose columns and directions match the sort exactly: an index on `name` does not serve `lower(name), id`.
A cursor also needs it only to stay fast, not to be correct.

No index is needed when a required filter first narrows the list to a small set, which is then cheap to sort.
Say so with `index=NoIndex(narrowed_by="...", reason="...")`.
The filter parameter has the column's name, the parameter is required, and some index starts with that column.
One month's budget lines are such a list: only one month is ever sorted.
That list is not declared yet, and doing so needs its `month` parameter named `year_month` like the column, and an index that starts with it.

**Prove it** with one call to `assert_pages_through` from `backend/tests/paging.py`.
Seed more rows than one page, with rows that tie on the sort and rows the filter leaves out.

### What the checks do

`backend/tests/architecture/test_collections.py` reads the contract and the models, in `just quick`.
It fails for a list with no declaration, and for a declaration that is incomplete or no longer true.
Lists that existed before the rule are in its `LEGACY` inventory, which only shrinks.
A body the contract cannot describe, such as a file or `dict[str, Any]`, needs an entry in `UNTYPED` with a reason.

## A permission

Permissions and roles live in the module's `permissions.py`.
Every permission states `agent_allowed`, and there is no default.

```python
PERMISSIONS = (Permission("budgets.view", agent_allowed=True),)
ROLES = (Role(FINANCE, frozenset({"budgets.view"})),)
```

A business module grants its own permissions to the company's roles in its `ROLES`.
Grants from different modules to the same role combine at startup.
The role names come from the users core, and the app refuses to start when a module names any other role.
The app also refuses to start when a role names a permission that no module declares.

## Errors

Raise a `ProblemError` subclass such as `NotFound`, `Forbidden` or `Conflict`, with a literal `code`, such as `raise NotFound("No claim has that identifier.", code="claim_not_found")`.
The app turns it into an RFC 9457 problem document with the right status code; framework errors receive `validation_failed` or the HTTP status name (such as `not_found`).
The code is lower case words joined by underscores, starts with the thing it is about, and does not change when the wording does.

## Business changes and the audit trail

A service that changes data calls `AuditService.record(...)` in the same transaction as the change.
The caller commits, so the change and its audit row land together or not at all.

## Dependencies

Each module provides its service and repository through FastAPI dependency functions, such as `get_audit_service`.
Tests override these functions, and the app never uses a global session or a service locator.

## Tests

Backend tests run against a real Postgres database whose name ends in `_test`.
The shared `client` fixture signs people in through the fake identity provider.
Architecture tests walk every installed route and check the rules above.

## Schemas and migrations

Each module owns one Postgres schema and one Alembic branch, named after the module.
Migrations create their schema, and no foreign key may reference a table in another schema.
Primary keys are UUIDv7 from `app.shared.ids.new_id`.
Schema ownership controls writes; it does not prohibit documented read-only joins across schemas.
See [ADR 0026](adr/0026-business-ownership-and-reporting-reads.md) for the read boundary.

## Feature folders

A business module with more than one area of work splits into feature folders, one per area, such as `budgets/lines/` and `knowledge/search/`.
Each feature folder holds its own `api.py`, `service.py`, `repository.py` and `schemas.py`, as far as that feature needs them.
The module root keeps what the features share: `api.py` mounts the feature routers, `permissions.py` and `__init__.py` export the public interface, and `models.py` holds the tables when several features share them.
A module's tests stay in its own `tests/` folder, and they may import the module's internals.
Not every feature has every file.
`reading/` holds pure helpers only, and `claims/review/` has no repository, because it reads and versions claims through the drafting service.

The rules are these.

- A feature repository is private to its feature.
  The `feature-repository` rule in `scripts/check_backend_architecture.py` discovers repositories and forbids imports from outside their feature.
  A consumer may use an owner's public service or port, or a documented database read contract for reporting.
- Read-only helpers with no database access go at the module root, such as `views.py` and `rules.py` in claims.
- The module's `__init__.py` is the only import point for other modules.
  The `module-interface` rule in `scripts/check_backend_architecture.py` rejects deeper imports in all static import forms.
- Each table has one owning feature repository, and only that feature writes it.
  Reporting repositories may read other features' or modules' tables under the read rules below.
- The search repository in knowledge applies access rules by reading collection rules in SQL.
  It is an existing example of controlled cross-feature reads, and writes only the search log it owns.
- Service interactions return deliberate public views rather than another feature's repository or ORM rows.

## Reporting reads

A report belongs to the business module responsible for its outcome, even when it reads several domains.
Budget Variance belongs to Budgets and may aggregate Budget and Claims data directly in a Budgets-owned reporting repository.
Variance now uses a scoped reporting repository; service-based reads remain allowed when appropriate.

- Document consumed tables/views, relevant columns and business meanings, the consumer, caller scope and affected migration tests in the module READMEs before adding direct cross-module SQL.
- Keep SQL in repositories, with department and reporting-period filters applied there where practical.
  Do not depend on frontend filtering for authorization.
- Keep foreign private models and repositories private.
  A database read contract permits specified SQL references, not arbitrary code imports or foreign writes.
- Preserve authoritative meanings such as latest-run approval, voiding, dates and category allocation.
  Use an owner-provided read query or view when copying those meanings would duplicate complex rules.
- Aggregate at the intended grain without multiplying amounts through joins, and include missing Budget or spending sides correctly.
- Run report tests when consumed schema or business meanings change.
  Check backend authorization, money precision and response compatibility as well as totals.
- Keep writes, audit and transaction handling under the owning domain's operations.
  The closed-months port used during Claim mutations remains an explicit domain integration.

## Business and application ownership

Business modules own their pages, domain-specific UI, client logic and tests.
Multiple data sources do not create a new module or move a business page to the application layer.
Frontend/backend naming should align by responsibility, without forcing matching files or empty modules.

The application layer owns routing, home, global auth/error pages, layouts and navigation composition.
Generic UI, theme tokens, transport and utilities stay in Shared.
Domain-specific vocabulary and policies, including expense categories, require a business owner and a public contract.
Reuse by several modules is not enough reason to put business policy in Shared.

Global frontend pages and layouts live under `frontend/src/app`.
Budgets owns the fixed category contract consumed by Claims; the Claims frontend reads the category operation through the generated client.

The frontend mirrors the same split.
`frontend/src/modules/<module>/<feature>/` holds the pages of one feature, and the module's `index.ts` exports the routes.

## Frontend modules

Each frontend module lives in `frontend/src/modules/<name>` and exports its pages and routes from `index.ts`.
It may import from `api` and `shared`, and from itself, but never from another module or from `app`.
Boundaries lint enforces this, and a module's feature folders count as part of that module.
Server calls use the generated query options, such as `usersSelfReadOptions()`, and never a hand-written URL.

## Routes agents can use

An agent can do everything a screen does, through the same routes ([ADR 0032](adr/0032-agents-can-do-everything-the-screens-do.md)).
[docs/agent-api.md](agent-api.md) explains each rule with the failure it prevents.
Check a feature against this list before review:

- The server computes every business value a screen shows, and returns it as a field.
- Every value an import writes can also be set with a normal operation.
- Every file export has a JSON read, and the export renders that read.
- The service and repository apply permissions and data scope, so no screen hides data the API returns.
- An import is staged: upload, read the issues as JSON, resolve them by operation, then apply the staged result by id.
  Applying refuses with `staged_result_changed` when it changed since it was read, and a second apply changes nothing.
- Every row a person can act on has a stable id or key, and aliases are only a convenience.
- Lists filter on the keys people use, such as department, year-month and category.
- Every list in a response is declared, as [Lists](#lists) describes.
- An edit to many rows has a batch operation with `dry_run`, which saves every row or none.
- A create is idempotent, through a natural key or an idempotency key.
- A stale write answers 409 with the current version and value.
- A derived value refuses an edit with a problem that names where to change it.
- Each problem has a stable `code`, the field path and what to do next, and the screen shows the server's text.
- `confirm=True` is on any operation that closes a lifecycle stage, overwrites other people's changes, changes many records at once or messages people.
- Every change writes an audit event that says whether an agent made it.
- Periods are machine values such as `2026-10`, with any label beside them.
- Work that can outlast a request is a job with status and result operations.
- A chain of steps returns `next_steps` from the server ([ADR 0033](adr/0033-next-steps-come-from-the-server.md)), filtered by permission, with `label` and `reason` written from templates.
- The agent's instructions and an eval task change in the same pull request as the workflow.

Architecture tests enforce the rules a test can see, in `backend/tests/architecture/test_agent_rules.py` (in `just quick`):

- Every file export (a GET that answers a file) has a JSON read declared in `EXPORT_READS`.
- Every multipart upload is declared as a stored file, or as a staged import whose read and apply operations take the staged id and whose refusal code is raised.
- Every update (PUT, PATCH or a verb such as `replace`) takes the version it read, as `version`, `expected_version` or `If-Match`.
- Every operation with a verb that ends a stage, overwrites, changes many records or sends (`close`, `approve`, `erase`, `undo` and the like) is `confirm=True` or has a reason in `CONFIRM_EXEMPT`.
- Every problem raised in the application passes a literal `code="..."`, and the problem schema declares `code`.

Each check has a shrink-only legacy inventory of gaps that existed before the rule: fix a route, remove its entry and lower the count.
Uploads, versions and problem codes are now at zero legacy entries; only the remaining legacy export and confirm entries stay in their inventories.
The tests do not see the rest of the checklist, which review still holds: that an import value can also be set by a normal operation, that a stale write answers with the current value, that a second apply changes nothing, what a problem's `detail` says, idempotent creates, batch and `dry_run`, jobs, audit contents and eval tasks.
They also cannot tell that an export's JSON read has the same content, or that the digest is checked on apply; they check that the declared operations exist, have the right shape, and that the code is raised somewhere.
A route that only serves bytes through a JSON-typed schema (the file read) cannot be told from a data read, so it is not listed as an export.

## Adding a module

Run `just new-module <name>`, with `--list` to start it with a paged list.
The scaffold creates the backend package, the migration, the tests and the frontend folder, registers the module in `composition.py`, and regenerates the contract and client.
Then fill the module in and run `just check`.
