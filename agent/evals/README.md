# Agent evals

This folder contains typed tasks, graders, reference solutions and the runner for Garden's agent evals.
See the [design and OpenObserve views](../../docs/agent-evals.md) for the runner flow, model comparison grid and trial trace thread.

## Layout

- `run.py` is the entry point, and `task_types.py` holds the types that every folder uses.
- `running/`: the reference runner, model trials and the login command.
- `world/`: fixtures, the proxy, the embedding server and the workspace files.
- `grading/`: graders and judges.
- `reporting/`: trial records, artifacts and telemetry export.
- `catalogue/`: the task registry and catalogue.
- `harnesses/`: one adapter per agent harness.
- `tasks/<area>/`: the tasks, with the shared task type and `task_*.py` auto-discovery in [`tasks/__init__.py`](tasks/__init__.py).

The tests of this code are in [`tests/evals/`](../tests/evals), in matching folders.
No other module sits at the top of `evals/`.

## Run the evals

Run the scripted reference solutions without a model:

```sh
just agent-eval --reference --fake-embedding
```

Reference mode requires each selected task to provide both `perfect` and `wrong` solutions, which run against the same Garden tools and real trial API used by model runs.
Each attempt gets a fresh clone of a seeded template database, an API process and a sealed home and workspace.
Knowledge tasks are cloned from a template with the demo data, and other tasks from one with the base seed only.
The fake embedder is deterministic, runs on an isolated loopback port and does not download a model.
Without `--fake-embedding`, a knowledge run reuses the configured embedding service or starts it with `just embedding-up` if it must download the pinned model.
Use `--no-embedding` to skip selected knowledge tasks that require embeddings.
Use `--task <id>` to select a task, or repeat the option to select several.
Use `--keep-failed` to retain failed trial databases for inspection.

The default mode runs real models in an agent harness, named with `--harness`.
The default harness, `dsh`, calls its models through the Garden gateway.
Set `GARDEN_EVAL_UPSTREAM_URL` and the comma-separated `GARDEN_EVAL_MODELS`, and set `GARDEN_EVAL_UPSTREAM_KEY` when the upstream requires it.
Use `--model <id>` to select a configured model (repeat it to compare several), `--repeat <n>` to change the default three trials per task and model, or `--jobs <n>` to change the default concurrency limit of two for dsh and one for a native harness.

Every run writes JSON results under `agent/dist/evals/runs/`.
OpenObserve receives trial records and traces when its local service is available, while JSON output remains available when telemetry export fails.
Both `just agent-eval` and `just eval-ui` start OpenObserve and apply the checked-in stream schemas, dashboards and generated task catalog automatically; run `just eval-dashboards` to refresh them directly.
The regression alert is also applied when `GARDEN_OPENOBSERVE_ALERT_DESTINATION` names an existing OpenObserve notification destination.
Stop the service with `just eval-down`; its named data volume and generated password file remain available for the next run.

## Add a harness

A harness is one adapter in [`harnesses/`](harnesses), registered in [`harnesses/__init__.py`](harnesses/__init__.py).
The adapter implements the `Harness` protocol in [`harnesses/base.py`](harnesses/base.py): its prerequisites and models, the configuration and command for one trial, and a parser from its event stream to normalized events.
The process group, budgets, loop findings, output capture and cleanup are shared in [`harnesses/process.py`](harnesses/process.py), so an adapter has none of them.
Nothing outside the registry may branch on a harness name.

A native harness subclasses `NativeHarness` in `harnesses/native.py`, which gives it the eval login, the sandbox, the isolation check and Garden's MCP server.
The adapter adds its model ID check, its command line and generated config (`turn`), its login flow and its event parser, and joins `LOGIN_HARNESSES`.

## Add a task

Scaffold a new task and unit test with:

```sh
just new-eval <task-id> --area claims --suite capability
```

This creates `tasks/<area>/task_<slug>.py` (auto-discovered by `tasks/__init__.py`) and `tests/evals/tasks/<area>/test_task_<slug>.py` with the standard state grader, `AnswerJudgeGrader`, `perfect`/`wrong` reference functions, and paraphrase test stub.

Tasks are typed Python values that conform to the `EvalTask` protocol in [`task_types.py`](task_types.py).
Each task supplies a unique id, prompt, asking person, expected confirmation (`approve`, `deny` or `none`), suite, area, graders, reference solutions and any task-specific fields.
Optional fields set tool-call, time or token budgets, disable web tools, or mark a task as requiring embeddings.
Choose an asking person whose permissions match the real user workflow the task is meant to measure.

Tasks in any area can be defined in auto-discovered `tasks/<area>/task_*.py` modules (including claim tasks and [`tasks/knowledge/task_next_steps.py`](tasks/knowledge/task_next_steps.py)), alongside the base task in [`tasks/__init__.py`](tasks/__init__.py).
Knowledge Q&A tasks are defined in [`tasks/knowledge/knowledge_answers.py`](tasks/knowledge/knowledge_answers.py), set `requires_embedding` and judge criteria, and are added to that module's `TASKS` dictionary.
The [`catalogue/registry.py`](catalogue/registry.py) module combines the registered tasks and supplies their ids to the CLI.

Prompt and harness standards (enforced by [`test_eval_standards.py`](../tests/evals/test_eval_standards.py)):
- Write prompts as natural first-person user requests. Do not add third-person prefixes such as `Marcus asks:`.
- Include every required structured input (filenames, dates, amounts) in the prompt unless the task specifically evaluates discovering them.
- Never inject `AGENTS.md` or task-specific rubric hints into `DSH_HOME` inside a harness adapter or `world/workspace_files.py`.
- Give each task a stable id and an `area` that groups related work in the dashboard.
- Set `suite` to `capability` for a newly measured ability or `regression` for a known behavior being protected.

## Set up a task's world

A task that needs more than the seed says so on the task itself, and the runner treats every task alike.

- `setup(context: FixtureContext)` runs once per trial, after the database clone and before the agent or reference solution starts, the same way in every harness and in reference mode.
- `context.as_person(email).call(operation_id, arguments)` calls the real API as that person, signed in with a browser session, so permissions, rules and audit apply as they do to them.
  Arguments are those of the agent tool: path and query parameters by name, a JSON body in `body`, and a local path for a file field.
  The calls do not count toward the agent's tool calls or save limit.
- `context.workspace` holds the files the prompt names.
- `context.set_now(moment)` and `context.advance(duration)` move the time the trial API reads.
  The agent, the fixtures and the graders all see it.
  Database defaults such as `now()` and the background worker keep the real time.
- What `setup` or a trigger returns is merged into `context.facts`, which state graders receive as `facts`.

`during` makes something happen while the agent works:

```text
during=(After("claims.claim.create", add_the_portal_line, nth=1),)
```

After the agent's nth successful call to that operation, the runner's proxy runs `add_the_portal_line(context, call)`, where `call.response` is what the API answered, and only then gives the agent the response.
A confirmation needs no trigger: when the API answers 428, the asking person approves or rejects through the confirmation API, as the task's `confirmation` says.

Never write rows with SQL: [`test_eval_standards.py`](../tests/evals/test_eval_standards.py) fails when anything but the runner's database lifecycle reaches it, or when a runner module singles out a task id.
If the API cannot express the state a task needs, that is a gap in the API ([ADR 0032](../../docs/adr/0032-agents-can-do-everything-the-screens-do.md)).
[`task_portal_drafts_and_variance.py`](tasks/claims/task_portal_drafts_and_variance.py) shows both `setup` and `during`.

## Add a grader

Every grader has a stable `id` and returns a result with a `pass`, `fail` or `unknown` verdict and a short reason.
A task passes only when all of its grader results pass.

Grader separation rules (enforced by [`test_eval_standards.py`](../tests/evals/test_eval_standards.py)):
- **State graders** verify persisted records through the trial API with a read-capable Agent login. Do not inspect free-text `answer` inside deterministic state graders, and do not grade exact free-text description prose when structured fields (amount, category, date, receipt hash) establish correctness.
- **Natural-language answer graders** must use `AnswerJudgeGrader` (or `KnowledgeAnswerGrader`) from [`grading/knowledge_grading.py`](grading/knowledge_grading.py) with semantic `criteria` and a scripted `reference_judge` for CI. Do not write exact English substring lists to grade free-form replies; real model runs call the run's independent judge (see [the judge settings](../../docs/agent-evals.md#the-judge)) and a judge result of `unknown` fails the trial.
- Add paraphrase unit tests proving the `reference_judge` accepts natural phrasings (including punctuation/synonyms) and rejects the `wrong` reference reply.

Put state graders beside their task domain in [`grading/grading.py`](grading/grading.py) or the matching suite module, and add focused positive and negative grader tests.
The claim grader in `grading/grading.py` shows API-backed state checks, while [`grading/knowledge_grading.py`](grading/knowledge_grading.py) shows `AnswerJudgeGrader`.

## Add reference solutions

Give every task selected by reference mode both a `perfect` solution and a `wrong` solution that demonstrates behavior the grader must reject.
The runner fails setup if either reference variant is missing.
Solutions receive a `ReferenceContext` and the typed task, call Garden tools through `context.call(...)`, and return the agent's final answer.
The context supplies the trial's API through the eval proxy, a signed-in Agent login and a workspace.
Put the state a task starts from in its `setup`, so that model trials get it too, and not in a solution.
A `wrong` solution that needs a person to act in the agent's place uses `context.fixtures.as_person(...)`.
Reference solutions do not call a model, but they exercise the real tool and grader path so they can prove that a grader accepts the intended outcome and rejects the counterexample.

For a new task, add both reference variants when the boundary has a meaningful negative case.
Run the selected pair with `just agent-eval --reference --task <id> --fake-embedding`.
The runner prints the grader reasons and writes the same trial records used by the dashboard and trace views.
