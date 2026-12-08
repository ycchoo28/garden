# Agent eval design and views

Garden's evals test whether an agent completes a user task through the real Garden API, with the right state and boundaries.
The eval runner lives under [`agent/tests/evals/`](../agent/tests/evals/README.md), and its decisions are recorded in [ADR 0029](adr/0029-own-agent-eval-system.md), [ADR 0030](adr/0030-agent-trace-contract.md), [ADR 0031](adr/0031-openobserve-for-evals-and-agent-telemetry.md) and [ADR 0034](adr/0034-agent-evals-run-in-several-harnesses.md).

## Design

Each attempt runs in its own trial world, based on a seeded database clone, an API process, an Agent login and an isolated dsh home and workspace.
Model trials use dsh and the configured model gateway; reference trials use scripted solutions against the same tools and trial API.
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
Reference runs provide repeatable checks for the task and graders, while real-model runs compare configured models across repeated attempts.
The terminal output and JSON summary remain available if OpenObserve cannot accept telemetry.

## Harnesses

`just agent-eval --harness <name>` chooses the agent harness that runs the model trials, and the default is `dsh`.
`--reference` runs scripted solutions and no harness, so it cannot be combined with `--harness`.
Every model trial records `harness`, `harness_version` and `harness_exit_code` in the run JSON and the eval stream, and the trial span carries `garden.eval.harness` and `garden.eval.harness_version`.
Cells and pass^k are per task, harness and model.
Records written before harnesses were recorded are dsh runs, and their `dsh_exit_code` is today's `harness_exit_code`.

## The judge

Some tasks grade the final answer with a language model, the judge.
A run that selects such a task checks the judge before the first trial and stops if it is missing.
Reference mode uses the scripted judges in the tasks and needs none of these settings.

| Setting | Meaning |
| --- | --- |
| `GARDEN_EVAL_JUDGE_URL` | Base URL of an OpenAI-compatible API, up to but not including `/chat/completions`. |
| `GARDEN_EVAL_JUDGE_KEY` | Bearer key for that API. It is removed from every record. |
| `GARDEN_EVAL_JUDGE_MODEL` | The judge's model ID. |

A judge of the same model family as a tested model is refused, so a model never grades its own answers.
The family is read from the model ID, with or without a provider prefix such as `openai/`.
To accept such a judge anyway, pass `--allow-same-family-judge`.
Every judged trial record names its judge in `judge_model` and says in `same_family_judge_allowed` whether that opt-out was given.
A judge that cannot be reached is an infrastructure error, and a judge that answers `unknown` or something unreadable fails the trial.

## Web tools

A task may set `web_tools_off`.
The dsh harness then runs without its `web_fetch` and `web_search` tools; its shell tool is not affected.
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
Token usage a harness did not report is recorded as unknown (`null`), never as zero.
Every trial that did not pass keeps its raw event stream, with credentials removed, at the record's `stream_path` under `agent/dist/evals/streams/`.

## The dsh harness

dsh calls the models in `GARDEN_EVAL_MODELS` through the trial API's model gateway, which forwards to `GARDEN_EVAL_UPSTREAM_URL`.
The record's `gateway_tokens` is what that gateway counted.
The gateway answers 502 for every upstream refusal, so after such a trial the runner sends the upstream one tiny request to learn whether the key or the quota is the cause.

## OpenObserve comparison grid

The checked-in [Evals dashboard](../observability/openobserve/dashboards/evals.json) reads trial records from the `garden_eval_trials` log stream.
Choose one or more tasks or models in the `Task` and `Model` multi-select dropdowns (or `All` for all values), and set `Run ID` to a specific run or `_o2_all_` for all runs. The checked-in dashboard opens on the newest run: `scripts/apply_openobserve.py` presets `Run ID` to the latest run when it applies the dashboard, and `just agent-eval` re-applies it after each run. Variable changes still need the highlighted Refresh button, because OpenObserve v1.1.2 has no auto-apply setting for dashboard variables.
Clicking a row in the table panels (`Task by model grid`, `Grader verdicts`, `Trials and traces` or `Generated artifacts`) offers `Open task in catalog`, which switches to the `Task catalog` tab filtered to that task only.
The comparison panels exclude the `reference` model so scripted checks do not affect model scores.

| Dashboard panel | View | What it shows |
| --- | --- | --- |
| Pass rate by task and model | Heatmap | Fraction of completed trials that passed for each task and model. |
| Pass^k by task and model | Heatmap | Whether every requested repeat passed without an aborted repeat. |
| Task by model grid | Table | Trial counts, passes, pass rate and the all-repeats `PASS` or `FAIL` value. |
| Tool calls, tokens, and duration | Bar chart | Average tool calls, tokens and elapsed seconds by task and model. |
| Pass rate trend by run | Line chart | Pass rate across runs for each model. |
| Selected run summary, Passing trials, Tool calls, Tokens, Duration seconds | Metrics | Aggregate results for the selected filters. |
| Grader verdicts | Table | Per-trial grader outcomes and failure reasons. |
| Trials and traces | Table | Per-trial metrics and a link to its trace. |

The Task by model grid exposes these columns:

| Task | Model | Trials | Passes | Pass rate | Pass^k |
| --- | --- | --- | --- | --- | --- |
| Task id | Model id | Completed and requested counts | Passed trial count | Passed divided by completed | `PASS` only when all requested repeats passed and none were aborted |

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
