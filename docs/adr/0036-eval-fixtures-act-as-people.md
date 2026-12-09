# 0036. Eval fixtures act as people through the API

Status: Accepted, 2026-12-09. Amends [ADR 0029](0029-own-agent-eval-system.md).

## Context

A task often needs more than the seed: an approved claim, a submitted one, or someone editing a record while the agent works.
The runner did this with branches on task ids, separately in reference and model mode, with rows written by SQL and threads that polled the database.
Fixtures could drift between the modes, skip the rules the product enforces, and race the agent.

## Decision

- **Declared on the task.** A task has a `setup` that runs before the agent starts and `during` triggers of the form "after the agent's nth successful call to an operation".
  Both modes and every harness run them, and a runner module never singles out a task.
- **Through the API, as people.** Fixtures call operations with a named person's browser session.
  They never write SQL, so permissions, rules and audit apply.
  A standards test enforces both rules.
- **A proxy the runner owns.** The agent's MCP server talks to it instead of the trial API.
  It forwards a request, runs the triggers on the answer and only then returns it, one request at a time.
- **Confirmations.** On a 428 the proxy has the asking person approve or reject through the confirmation API.
  This replaces the scripted browser of ADR 0029, so reference runs no longer start the web app.
  The browser end-to-end tests keep covering the confirmation page.
- **A trial clock.** With `GARDEN_EVAL_CLOCK` on, the API has an internal route that moves the time every request reads.
  The route is not in the contract, the proxy refuses to forward it, and settings refuse the setting outside `dev`.
  A trial whose setup moved the time gets new Agent logins, because the template's may have expired.
- **A template per seed.** Knowledge tasks start from the demo data and other tasks from the base seed, so no fixture has to delete what another seed added.

## Consequences

- A fixture can only build states the API can reach.
  A task that needs another one waits for the API to offer it.
- A mid-run event happens at the same point of every trial, at the price of the agent's requests being served one at a time.
- The clock does not move database defaults such as `now()` or the background worker.
- The sandbox of a native harness shares the network, so the proxy steers the agent and is not a boundary against it, as before with the trial API.
