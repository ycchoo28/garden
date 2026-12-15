# Agent eval design and views

Garden's evals test whether an agent completes a user task through the real Garden API, with the right state and boundaries.
The eval runner lives under [`agent/evals/`](../agent/evals/README.md), and its decisions are recorded in [ADR 0029](adr/0029-own-agent-eval-system.md), [ADR 0030](adr/0030-agent-trace-contract.md), [ADR 0031](adr/0031-openobserve-for-evals-and-agent-telemetry.md), [ADR 0034](adr/0034-agent-evals-run-in-several-harnesses.md) and [ADR 0036](adr/0036-eval-fixtures-act-as-people.md).

## Design

Each attempt runs in its own trial world, based on a seeded database clone, an API process, an Agent login and an isolated harness home and workspace.
Model trials run in an agent harness ([Harnesses](#harnesses)); reference trials use scripted solutions against the same tools and trial API.
The diagram shows the default harness, dsh.
Graders check the API state, answer constraints or knowledge answer, then the runner writes a JSON record and sends logs and traces to OpenObserve when it is available.

```mermaid
flowchart LR
    Task[Typed task: prompt, person, graders] --> Runner[just agent-eval]
    Runner -->|model, repeat| DSH[dsh and configured model]
    Runner -->|reference| Script[perfect or wrong solution]
    DSH --> Trial[Isolated trial world]
    Script --> Trial
    Trial --> Tools[Garden MCP and API]
    Tools --> State[(Trial database)]
    Grader[State grader] -->|reads through API| Tools
    DSH --> Answer[Final answer]
    Script --> Answer
    Answer --> Grader
    Grader --> Record[Trial record and run JSON]
    Trial --> Telemetry[Trial trace and correlated log]
    Record --> Observe[OpenObserve]
    Telemetry --> Observe
    Observe --> Grid[Evals dashboard]
    Observe --> Thread[Trace details and thread view]
```

The trial database is disposable and separate from the developer database.

## The trial world

A task declares what its world holds before the agent starts (`setup`) and what happens while it works (`during`), and its fixtures act through the real API as named people ([ADR 0036](adr/0036-eval-fixtures-act-as-people.md), [how to write them](../agent/evals/README.md#set-up-a-tasks-world)).
The agent's MCP server talks to a proxy that the runner owns, in every harness and in reference mode.
The proxy runs a trigger, or has the asking person answer a confirmation, after the API has answered and before the agent sees the answer.
dsh's model requests go to the trial API directly.
The trial API runs with `GARDEN_EVAL_CLOCK`, which lets fixtures move request time while background jobs (such as knowledge batch preparation) and database defaults (`now()`) keep real time; settings refuse it outside `dev`, and `backend/tests/test_eval_clock.py` proves it adds only the unguarded clock route.
Reference runs provide repeatable checks for the task and graders, while real-model runs compare configured models across repeated attempts.
The terminal output and JSON summary remain available if OpenObserve cannot accept telemetry.

## Harnesses

`just agent-eval --harness <name>` chooses the agent harness that runs the model trials, and the default is `dsh`.
`--reference` runs scripted solutions and no harness, so it cannot be combined with `--harness`.
Every model trial records `harness`, `harness_version` and `harness_exit_code` in the run JSON and the eval stream, and the trial span carries `garden.eval.harness` and `garden.eval.harness_version`.
Cells and pass^k are per task, harness and model.
Records written before harnesses were recorded are dsh runs, and their `dsh_exit_code` is today's `harness_exit_code`.

| `--harness` | Command line | Models | Platform |
| --- | --- | --- | --- |
| `dsh` (default) | dsh | `GARDEN_EVAL_MODELS`, through Garden's model gateway | any |
| `claude` | Claude Code | `--model` with a full ID, with its own eval login | Linux and WSL |
| `codex` | Codex | `--model` with a full ID, with its own eval login | Linux and WSL |
| `agy` | Antigravity CLI | `--model` with a full ID, with its own eval login | Linux and WSL |
| `opencode` | OpenCode | `--model provider/model`, with its own eval login | Linux and WSL |

`dsh` is Garden's own agent path.
The others are native harnesses: each calls its provider itself, with its own login and models, and reaches Garden only through `garden mcp`.
`--model` may be repeated to compare several models, and a native harness refuses an alias such as `sonnet`, because it moves.
`--effort` sets the reasoning effort where the harness takes one.
A native harness runs one job at a time unless `--jobs` says more.

## Eval logins

A native harness runs with a login of its own, never your everyday one:

```bash
just agent-eval-login claude            # a subscription, through `claude setup-token`
just agent-eval-login claude --api-key  # or an Anthropic API key
just agent-eval-login codex             # sign in with a device code
just agent-eval-login codex --api-key   # or an OpenAI API key
just agent-eval-login agy               # sign in with Google (not verified with an account yet)
just agent-eval-login agy --api-key     # or a Gemini API key
just agent-eval-login opencode --model anthropic/claude-haiku-5-5   # OpenCode asks for the provider
```

The command asks one short question with the new login and saves it only if that works.
Logins live in `~/.config/garden-evals/logins` (`GARDEN_EVAL_LOGIN_DIR` moves them, outside the repository), readable only by you.
Their values are removed from records, logs and recorded streams.
A login that is a credential file is lent to one trial at a time, and the file the harness rewrote is saved back, also after a killed run.
A run without a login stops before the first trial and prints the login command, and every run first asks each model one short question.
CI has no logins and runs no native harness.

## Isolation

A trial must not pick up your instructions, skills, memory, MCP servers or keys.

- **Sandbox.** A native harness runs inside bubblewrap (`sudo apt-get install bubblewrap`).
  The trial's home and workspace are writable, and the system, the harness installation and the Garden agent package are read-only.
  The rest of your home, the repository, the tasks and their graders do not exist inside it.
  It protects files and is not a network boundary.
  There is no unsandboxed fallback, so inside it the harness's own permission prompts are off.
- **Environment.** Every harness, dsh included, gets an allowlist: `PATH`, locale, time zone and proxy settings, plus what its adapter sets.
- **Before launch.** The run refuses a trial where an instruction or skill file is discoverable, or where a generated home holds a file the adapter did not write.
- **MCP servers.** The harness must load Garden's server and nothing else.
  A trial that loads anything else is stopped as an infrastructure error, and the record's `mcp_verified` says whether the harness listed its servers.
- **Web tools** are off in a native trial, except for agy's `search_web`, which it cannot switch off.
  The shell and file tools stay, inside the sandbox, and using any tool that is not Garden's is recorded as a finding.

## The judge

Some tasks grade the final answer with a language model, the judge.
A run that selects such a task checks the judge before the first trial and stops if it is missing.
Reference mode uses the scripted judges in the tasks and needs none of these settings.

| Setting | Meaning |
| --- | --- |
| `GARDEN_EVAL_JUDGE` | `openai` (default) or `claude`. |
| `GARDEN_EVAL_JUDGE_URL` | Base URL of an OpenAI-compatible API, up to but not including `/chat/completions`. |
| `GARDEN_EVAL_JUDGE_KEY` | Bearer key for that API. It is removed from every record. |
| `GARDEN_EVAL_JUDGE_MODEL` | The judge's model ID. |

With `GARDEN_EVAL_JUDGE=claude` the judge is Claude Code with the Claude eval login, in the same sandbox and with no tools.
It needs no URL or key, its model is `claude-sonnet-5-5` unless `GARDEN_EVAL_JUDGE_MODEL` names another, and its effort is `low` unless `GARDEN_EVAL_JUDGE_EFFORT` says otherwise.
It is of the same family as a tested Claude model, so such a run needs `--allow-same-family-judge`:

```bash
GARDEN_EVAL_JUDGE=claude just agent-eval --harness claude --model claude-haiku-5-5 --effort medium \
  --allow-same-family-judge --repeat 1 --task draft-one-receipt --task withdraw-claim-approved \
  --task withdraw-claim-denied --task knowledge-hotel-limit
```

A judge of the same model family as a tested model is refused, so a model never grades its own answers.
The family is read from the model ID, with or without a provider prefix such as `openai/`.
To accept such a judge anyway, pass `--allow-same-family-judge`.
Every judged trial record names its judge in `judge_model` and says in `same_family_judge_allowed` whether that opt-out was given.
A judge that cannot be reached is an infrastructure error, and a judge that answers `unknown` or something unreadable fails the trial.

## Web tools

A task may set `web_tools_off`.
The dsh harness then runs without its `web_fetch` and `web_search` tools; its shell tool is not affected.
Claude Code and Codex trials never have web tools; agy cannot switch its search off, so it refuses such a task.
A harness that cannot switch web tools off refuses the task before the first trial.

## Reading results

Every model trial has an outcome kind, in the run JSON, the eval stream and the terminal summary.

| Outcome | Meaning |
| --- | --- |
| `passed` | The harness finished and every grader passed. |
| `failed` | The agent got it wrong: a grader failed, or the harness reported an error the agent can cause. |
| `budget_exceeded` | The trial was stopped at its tool-call, time or token budget. |
| `infrastructure_error` | The trial says nothing about the agent: setup, login, rate limit, provider outage or an event stream with no final answer and no error. |

Infrastructure errors are left out of pass rates and counted separately in each cell, and a cell that is missing a verdict never passes pass^k.
A login failure or an exhausted quota stops the run, the repeats that did not run are recorded as aborted, and the summary says why.
Token usage a harness did not report is recorded as unknown (`null`), never as zero, and so is `cost_usd`.
`cost_usd` is the harness's own figure; under a subscription it is an estimate, not a charge.
Results of different harnesses are not one population: each brings its own system prompt, tool loop and token accounting.
Every trial that did not pass keeps its raw event stream, with credentials removed, at the record's `stream_path` under `agent/dist/evals/streams/`.

## The dsh harness

dsh calls the models in `GARDEN_EVAL_MODELS` through the trial API's model gateway, which forwards to `GARDEN_EVAL_UPSTREAM_URL`.
The record's `gateway_tokens` is what that gateway counted.
The gateway answers 502 for every upstream refusal, so after such a trial the runner sends the upstream one tiny request to learn whether the key or the quota is the cause.

## The claude harness

Claude Code runs headless with `--output-format=stream-json`, a trial `CLAUDE_CONFIG_DIR`, only the generated MCP config, no settings sources, skills or saved session.
Tokens are input, cache writes, cache reads and output, reported per model message, so the token budget acts during a turn.
It lists its MCP servers when it starts, so every trial is verified.
Real-model runs on `claude` (for example `claude-haiku-5-5` with `GARDEN_EVAL_JUDGE=claude`) run against Garden through MCP only, without the `SKILL.md` guides, so operation descriptions carry the rules those agents need.

## The codex harness

`codex exec --json` with a generated `config.toml` in the trial's `CODEX_HOME`, no saved session, and web search, project instructions, skills, subagents and account features off.
Trial folders are under `/var/tmp`, because Codex will not set itself up under the system temp folder.
It runs one job at a time, because it replaces its refresh token and the old one then stops working.

- **Tokens** are input and output; cached input and reasoning are already inside them. They are reported once, when the turn completes, so the token budget acts only then. A turn that is stopped or fails has unknown tokens.
- **Cost** is not reported.
- **MCP servers** are not listed, so `mcp_verified` is false. A call to any other server ends the trial as an infrastructure error.

```bash
just agent-eval-login codex
GARDEN_EVAL_JUDGE=claude just agent-eval --harness codex --model gpt-6-luna --effort medium \
  --repeat 1 --task draft-one-receipt --task withdraw-claim-approved \
  --task withdraw-claim-denied --task knowledge-hotel-limit
```

## The agy harness

`agy --print --output-format=stream-json` with a trial `HOME`, where its settings and MCP config are generated at their fixed places.
It is told to keep its login in a file, never in the desktop keyring, and to retry a refused request only twice.
It runs one job at a time.
agy writes its own bundled skills into the trial home when it starts; they are part of the command line, not yours.

- **Model and effort** are passed apart: `--model gemini-3.8-flash --effort medium`, not `gemini-3.8-flash-medium`. agy refuses a model it does not know, and the run stops.
- **Tokens** are input, cache reads and output, reported after each model response, so the token budget can act during a turn.
- **Cost** is not reported.
- **MCP servers** are not listed, so `mcp_verified` is false. An answer from any other server ends the trial as an infrastructure error.
- **Web:** `search_web` cannot be switched off. A search is recorded as a non-Garden tool finding.

The Google sign-in has not run with a real account. The login command tests the new login from a fresh home before saving it, so the first `just agent-eval-login agy` also shows whether a sign-in works from a relocated home.
If it does not, the command saves nothing and this harness cannot be used with a subscription.

```bash
just agent-eval-login agy
GARDEN_EVAL_JUDGE=claude just agent-eval --harness agy --model gemini-3.8-flash --effort medium \
  --repeat 1 --task draft-one-receipt --task withdraw-claim-approved \
  --task withdraw-claim-denied --task knowledge-hotel-limit
```

## The opencode harness

OpenCode runs with a trial `HOME` and `XDG_*` folders and a generated config.
Each trial starts its own `opencode serve` inside the sandbox, on a random port with a random password, and stops it with the trial.
The shared background service of your everyday OpenCode is never used.

The trial does not use `opencode run --standalone`, although that also means a private server.
It sends the first model request before the MCP servers have connected, so the agent would have no Garden tools.
`agent/evals/harnesses/opencode_turn.py` starts the server, waits for Garden's tools and only then sends the prompt.
If they never connect, the model is not asked and the trial is an infrastructure error.

- **Model and effort:** `--model` is OpenCode's own `provider/model`, for a provider the eval login covers. `--effort` is the name of one of the model's variants, and OpenCode refuses one the model does not have.
- **Tokens** arrive after each model response. OpenCode can leave out the last one, so the total is corrected when the turn ends; a trial stopped early has what was reported until then. Cached and reasoning tokens are counted once.
- **Cost** is what OpenCode computes from its price list, and unknown when that is zero, as with a subscription.
- **MCP servers** are read from the private server before the prompt, so `mcp_verified` can be true.
- **Tools:** questions, subagents and the web tools are denied.
- **Waits:** OpenCode retries a rate limit or an outage for about a minute and a half. If the provider asks for a wait of more than a minute, the trial ends at once as an infrastructure error.
- It runs one job at a time. A token it refreshes is saved back from its database, also after a budget or a killed run.

OpenCode has run only with a scripted model and a made-up key.
The first real run has to show that the provider sign-in finishes inside the sandbox, that a refreshed token is saved back, and that the provider accepts the model and effort.

```bash
just agent-eval-login opencode --model anthropic/claude-haiku-5-5
GARDEN_EVAL_JUDGE=claude just agent-eval --harness opencode --model anthropic/claude-haiku-5-5 \
  --effort medium --allow-same-family-judge --repeat 1 --task draft-one-receipt \
  --task withdraw-claim-approved --task withdraw-claim-denied --task knowledge-hotel-limit
```

## OpenObserve comparison grid

The checked-in [Evals dashboard](../observability/openobserve/dashboards/evals.json) reads trial records from the `garden_eval_trials` log stream.
Choose one or more tasks, harnesses or models in the `Task`, `Harness` and `Model` multi-select dropdowns (or `All` for all values), and set `Run ID` to a specific run or `_o2_all_` for all runs. The checked-in dashboard opens on the newest run: `scripts/apply_openobserve.py` presets `Run ID` to the latest run when it applies the dashboard, and `just agent-eval` re-applies it after each run. Variable changes still need the highlighted Refresh button, because OpenObserve v1.1.2 has no auto-apply setting for dashboard variables.
Clicking a row in the table panels (`Task by harness and model grid`, `Grader verdicts`, `Trials and traces` or `Generated artifacts`) offers `Open task in catalog`, which switches to the `Task catalog` tab filtered to that task only.
The comparison panels exclude the `reference` model so scripted checks do not affect model scores.
They group by harness as well as model, so one model run by two harnesses is two results.
Infrastructure errors are in no pass rate and have a table of their own.
A record from before the harness was recorded is shown as `dsh`.
Tokens, cost, harness version and MCP verification show `unknown` in the trials table when a record has none.
The `Harness` dropdown lists the harness names found in the records, so records that old are only under `All` until a newer `dsh` run exists.

| Dashboard panel | View | What it shows |
| --- | --- | --- |
| Pass rate by task, harness and model | Heatmap | Fraction of graded trials that passed. |
| Pass^k by task, harness and model | Heatmap | Whether every requested repeat passed without an aborted repeat; runs with an infrastructure error are left out. |
| Task by harness and model grid | Table | Graded trials, passes, pass rate, the all-repeats value and the count of infrastructure errors. |
| Tool calls, tokens, and duration | Bar chart | Averages of graded trials by task, harness and model; no token bar when none were reported. |
| Pass rate trend by run | Line chart | Pass rate across runs by their start time (UTC), one line for each harness and model. |
| Totals by harness and model | Table | Graded trials, passes, tool calls, tokens, cost and duration, with the number of trials that reported no tokens or cost. |
| Infrastructure errors | Table | Trials that say nothing about the agent, with their reason. |
| Grader verdicts | Table | Per-trial outcome kind, grader results and failure reasons. |
| Trials and traces | Table | Per-trial harness version, outcome kind, MCP verification, metrics, tokens, cost and a trace link. |

The grid's all-repeats value is `PASS` only when all requested repeats of every graded run passed and none were aborted, and `NOT GRADED` when every run had an infrastructure error.

The regression alert reports each failing task apart for each harness and model, and infrastructure errors do not trigger it.

Both `just agent-eval` and `just eval-ui` start the local viewer and apply the checked-in stream schemas, dashboards and generated task catalog automatically; run `just eval-dashboards` to refresh them at any time without running trials.
OpenObserve listens on `127.0.0.1:55086` by default, and `GARDEN_EVAL_OPENOBSERVE_PORT` selects another loopback port.
The local root password is stored in the ignored `var/openobserve.env` file.

## Trial trace and thread view

The trial root span is named `task / model / repeat` and carries the run, trial, task, suite, area, model and repeat identifiers.
The gateway and API spans follow the shared trace contract and use the propagated trace context to keep one trial together.
By default, model spans contain metadata such as status, token counts and tool names, while prompt and answer capture stays off unless an explicit development or eval setting enables it.

```mermaid
sequenceDiagram
    participant Trial as Trial root span
    participant DSH as dsh agent
    participant Gateway as Model gateway
    participant API as Garden MCP and API
    participant Grader as Task graders
    Trial->>DSH: Run the task prompt
    loop Agent turns
        DSH->>Gateway: Request a model response
        Gateway-->>DSH: Answer or requested tool call
        DSH->>API: Invoke a Garden tool with trace context
        API-->>DSH: Tool result
    end
    Trial->>Grader: Check trial state and answer
    Grader-->>Trial: Verdict and reason
```

A native harness calls its model itself, so its trace has no gateway spans.
It has the trial root, the Garden MCP server's tool spans and the API spans, joined by the trace context given to the MCP server.
The runner forwards the MCP server's spans, so the collector's credentials never enter the sandbox.

In the dashboard's Trials and traces table, open a row's trace link to view the matching trace in OpenObserve.
The thread view groups the trial root with its correlated gateway and API spans, so a reader can move from a failed verdict to the operations that preceded it.
Trial log rows include the same trace id, task id, model, repeat and grader reasons for filtering and drill-down.

The dashboard definition is versioned in [`observability/openobserve/dashboards/evals.json`](../observability/openobserve/dashboards/evals.json) and applied by [`scripts/apply_openobserve.py`](../scripts/apply_openobserve.py).
OpenObserve owns the exact layout of its trace and thread views, while the spans, attributes, dashboard panels and queries are defined in this repository.

## Task catalog and title calls

The `Garden agent evals` dashboard has a `Task catalog` tab with every registered question, its suite, confirmation policy, budgets and automated checks.
`just eval-dashboards` reads the same registry as the eval runner and refreshes the catalog without running any trials.
It declares missing stream fields without creating fake observations, so empty or reference-only streams show no data instead of schema errors.
The catalog is independent of the dashboard time range.
The Evals tab uses the selected time range; its default is seven days so setup runs remain visible the next day.

DSH can send a separate request to create a short session title.
That request wraps the human message in a JSON array and asks the model to generate a title.
The task execution uses its own model request with the original task prompt and agent context.
Recognized title calls have the span name `chat conversation_title` and `garden.model.side_call.type=conversation_title`.
They retain the Garden conversation ID and trial trace, and use a separate `gen_ai.conversation.id` ending in `:title` for consumers that group conversations.
OpenObserve's whole-trace Thread view can still combine auxiliary messages.
Headless model evals disable the automatic LLM title provider and use DSH's deterministic title fallback, avoiding the extra request and its token cost.
Interactive sessions retain automatic title generation.
Their usage remains included in gateway model usage.
Previously stored traces keep their original attributes.

Local app and eval exporters use the `garden_eval_traces` stream.
If you configure an exporter yourself, include `stream-name=garden_eval_traces` in its OTLP trace headers for the monitoring dashboard.

### Tool payloads, runtime context and generated artifacts

Eval tracing captures bounded tool arguments and JSON results in development mode.
Production content capture remains disabled.
The model gateway and harness housekeeping requests are not displayed as business tool calls.
DSH runtime-context snapshots are stored in `garden.model.runtime_context`, while the captured human conversation retains the actual task question.
This changes trace presentation only; the model still receives its runtime context.

The `Generated artifacts` panel shows the claim state and generated workspace file previews saved before trial cleanup.
The same snapshot is on the trial root and its `eval.artifacts` child span.
Text previews are bounded; binary files have metadata and a digest rather than a full download.
Workspace symlinks are excluded.
A captured draft is a historical snapshot, not a live claim page backed by the deleted trial database.

The frontend dependency graph contains no `picomatch` and its high-severity audit remains strict.
The unchanged DSH installer lockfile retains `picomatch` through the required `@deepseek-ai/dsh-hmr` package.
The user-approved exception for GHSA-fc5q-39xc-vjpf is recorded only in `security/dsh-audit-exceptions.json`; it is not a global scanner ignore.
Revisit it when that parent drops `picomatch` or a patched release becomes available.
