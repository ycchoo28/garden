# 0034. Agent evals run in several harnesses behind one interface

Status: Accepted, 2026-12-09. Amends [ADR 0029](0029-own-agent-eval-system.md).

## Context

ADR 0029 built the eval runner around dsh and expected that a second harness would need only a thin adapter.
Garden's command, MCP server and skills are meant for any agent, and people use other agent command lines such as Claude Code, Codex, OpenCode and agy.
To measure those, the same tasks, trial worlds and graders must run in each of them.

## Decision

- **One interface.** A harness adapter says what it needs before a run, prepares one trial (configuration, command and environment) and reads its own event stream into normalized events: tool call, token usage, final answer, loaded MCP servers and error, with whether the error is infrastructure.
- **Shared process code.** The process group, budgets, loop findings, output capture and cleanup are written once, and adapters have none of them.
- **One registry.** `--harness <name>` picks the adapter, `dsh` by default.
  Nothing outside the registry branches on a harness name.
- **The record says who ran.** Every model trial records the harness and its version, and cells and pass^k are per task, harness and model.
  Older records are dsh runs.
- **dsh keeps its gateway.** Routing models through Garden's model gateway is part of the dsh adapter, not of the runner.
  Other harnesses call their own provider with their own login, so the gateway does not count their tokens.

- **Outcome kinds.** A trial is `passed`, `failed`, `budget_exceeded` or `infrastructure_error`.
  Only the first three are verdicts on the agent: infrastructure errors are left out of pass rates, a cell missing a verdict never passes pass^k, and a login failure or exhausted quota stops the run.

- **Independent judge.** A run with judged tasks names its judge before the first trial and never borrows the tested model's gateway or default model.
  A judge of the tested model's family is refused unless the developer opts out, and the trial record says that they did.

## Consequences

- Adding a harness is one module and one registry entry.
- Results from different harnesses are not one population: a harness brings its own system prompt, tool loop and token accounting.
