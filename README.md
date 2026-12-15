# Garden

[![check](https://github.com/ycchoo28/garden/actions/workflows/check.yml/badge.svg)](https://github.com/ycchoo28/garden/actions/workflows/check.yml)

Garden is a small internal portal for team spend at a fictional company, Fernhill Studio.
It is a modular FastAPI and Vue 3 codebase, built to show how the checks around the code let coding agents change it safely.
It also ships a `garden` command and an MCP server, so an agent can act for a signed-in person, within what that person may do.

## The gardening idea

Gardening means designing and maintaining the environment that coding agents work in, so that their changes stay correct.
A model writes code quickly, and nobody reviews every line, so the rules have to be enforced by tools instead of memory.
Garden keeps these rules in the repository:

- Architecture tests walk every installed route and fail when a route has no permission check and is not listed as public ([ADR 0010](docs/adr/0010-deny-by-default.md)).
- Every route declares an operation id and a description with `op(...)`, and a test fails on two routes with the same id ([ADR 0011](docs/adr/0011-operation-declarations.md)).
- Import contracts in `backend/pyproject.toml` stop core modules from importing business modules, and `scripts/check_backend_architecture.py` enforces the four layers of each module ([ADR 0002](docs/adr/0002-layers-and-dependency-injection.md), [ADR 0027](docs/adr/0027-architecture-enforcement.md)).
- The API contract carries each route's permission as `x-permission` and its agent metadata as `x-agent`, and the `garden` command and MCP server build their tools from that contract ([ADR 0023](docs/adr/0023-cli-discovery-and-mcp.md)).
- Every permission states whether an agent may hold it, with no default ([ADR 0022](docs/adr/0022-agent-login-permissions.md)).
- A critical action taken by an agent waits for the person's confirmation in the browser, and the confirmation is bound to that one request ([ADR 0012](docs/adr/0012-confirmation-gate.md)).
- `just new-module` creates a module from one template, and CI builds a throwaway module from it and runs the full check on that module ([ADR 0013](docs/adr/0013-scaffold.md)).
- Every business change writes its audit row in the same transaction ([ADR 0008](docs/adr/0008-audit-in-the-same-transaction.md)).
- The rules for working in the repository are in [AGENTS.md](AGENTS.md), and the decisions behind them are in [docs/adr](docs/adr/README.md).

## Architecture at a glance

```mermaid
flowchart LR
  person["Person in a browser"] --> spa["Vue 3 web app :55173"]
  agent["Coding agent"] --> cli["garden command and MCP server"]
  spa -->|"/api and /auth"| api["FastAPI API :55000"]
  cli -->|"bearer Agent login"| api
  api --> db[("Postgres 17 with pgvector :55432")]
  api --> oidc["Fake OIDC provider :55081"]
  api --> gateway["Model gateway /api/agent/model/v1"]
  gateway -.->|"off until an upstream is set"| upstream["Model upstream"]
  worker["Procrastinate worker"] --> db
  worker -.-> embed["llama.cpp bge-m3 :55083, optional"]
```

The API is one FastAPI app with one Postgres database, split into modules.
Core modules are users, audit, files, approvals and agent.
Business modules are claims, budgets and knowledge.
Each module owns one Postgres schema, and no foreign key crosses schemas.
Business responsibility determines ownership of pages and features, including reports that use several domains.
Reporting repositories may read other modules' tables through documented read contracts; writes remain domain-owned ([ADR 0026](docs/adr/0026-business-ownership-and-reporting-reads.md)).
The worker runs the same code as the API and handles the background jobs of the knowledge module.
The web app is a Vue 3 single-page app that calls the API through a client generated from the contract.
The `garden` command and its MCP server use the same contract, and they show only the tools the signed-in person may use.

## Where to look

The key design lives in the module folders, so start there.

- `backend/app/composition.py` is the one module registry, and it lists every installed module.
- Each module has a `README.md` that says what it owns.
- A module's `permissions.py` names its roles, and its `flows.py` holds the approval steps as data.
- A module's `ports.py` says what it needs from another module.
- Large modules split into feature folders, as [docs/code-patterns.md](docs/code-patterns.md#feature-folders) describes.
- `backend/app/core/` is the foundation that every module uses.
- `backend/tests/architecture/` and the import contracts in `backend/pyproject.toml` hold the rules that the checks enforce.
- To read one module end to end, start with `backend/app/modules/claims/`.
  Its drafting and review features, the approvals core and the closed-months port show the whole pattern.

## One contract, many clients

`contracts/openapi.json` is generated from the routes by `just api`, and nobody edits it by hand.
Three things come from it.

- The typed frontend client in `frontend/src/api/generated/`, with Vue Query hooks and Zod schemas.
- The `garden` command and its MCP server.
  A route becomes a tool when it carries `x-agent` metadata and names an `x-permission` that the person holds.
- The contract version, a fingerprint that every response carries in the `X-Garden-Contract-Version` header.

When a response shows a new version, the `garden` command fetches the contract again and rebuilds its tools.
When the portal's minimum CLI version is newer than the command, the command stops with an error that says how to install a newer `garden`.
`just api-check` fails when the committed contract or client is stale, and `just quick` runs it, so CI catches drift.

## Hardware

- Docker with Compose, running on a machine with about 4 to 8 GB of RAM.
  Postgres, the API, the worker and the Rsbuild dev server together are the main load.
  These figures are estimates, not measurements.
- Disk for the container images (Postgres 17 with pgvector, the fake identity provider, and the llama.cpp image when you use embeddings), plus Python and JavaScript dependencies.
  I have not measured the image sizes.
- The optional local embedding model is `bge-m3`, quantised to Q8_0, and its file is about 0.63 GB (634,553,760 bytes at the pinned revision).
  `just models` downloads it and checks its SHA-256, and `just embedding-up` starts the server.
  Preparing a knowledge batch and searching the knowledge both call that server, so the policy search in the demo needs it running.
- No external model key is needed for the web-only demo or for the full demo with its local fake model.

## Quick start

Clone the repository and install Docker with Compose first.
Docker must be running with Linux containers before either demo command.
On Linux, install Docker Engine and the Compose plugin, then start the daemon and ensure your user can access it.
On macOS, install and start Docker Desktop.
On native Windows, Docker and Compose must be available to Windows commands; a Docker CLI installed only inside WSL is not detected.
Run the demo inside WSL or provide a session-scoped Windows Docker bridge, or install and start Docker Desktop with its WSL 2 backend and Linux containers.
Bootstrap installs the user-local command runner and toolchains without administrator access, but does not install Docker.
From the clone, run two commands on Linux or macOS:

```sh
source scripts/bootstrap.sh
just demo
```

On native Windows, run these in PowerShell:

```powershell
Get-Content .\scripts\bootstrap.ps1 -Raw | Invoke-Expression
just demo
```

Bootstrap reuses working tools on PATH and otherwise installs checksum-verified Just 1.58.0, uv 0.13.1, Bun 1.4.3 and Node 26.13.0 into your user profile.
Node must be at least version 24.
Windows bootstrap also locates Git Bash or installs a checksum-verified portable Git, and updates the current and user PATH.
POSIX bootstrap must be sourced to update the current shell's PATH.
Supported bootstrap hosts are Linux and macOS on x64 or ARM64, and Windows on x64.
Inside WSL 2, `just demo` opens CLI sign-in in the Windows browser automatically.
No extra browser package or `BROWSER` setting is required.
Installing `wslu` and setting `BROWSER=wslview` are optional if you prefer that opener.

`just demo` initializes `.env` and missing dependencies, validates the saved model upstream, publishes the agent downloads, and starts the seeded portal.
When model settings are missing or unusable, it offers a provider menu (OpenRouter, OpenAI, another OpenAI-compatible URL, or the local fake model), then asks for a hidden API token.
Models are picked from the upstream's list by filter text, number or exact id, and the default is chosen by number; the list is not dumped.
A failed check prints the upstream's HTTP status, its message and a hint, then returns only to the step that failed (key, model or URL).
Before saving, it shows a summary with the key masked.
Choose the local fake model from the menu, or enter `fake` at the URL prompt, to use the built-in local fake model without an external key.
Non-interactive runs (`--non-interactive` with the `GARDEN_AGENT_MODEL_*` variables) print the same reason and fail without prompting.
The four `GARDEN_AGENT_MODEL_*` settings are saved only in the portal `.env`, with restricted file permissions, and reused after validation on later starts.
Neither the installer nor the client configuration receives the upstream key ([ADR 0024](docs/adr/0024-model-gateway.md)).
The fake model returns a fixed reply and does not reason or call tools.

Once the portal is healthy, the command runs its installer, opens CLI sign-in so you can choose a seeded persona, writes the `dsh` configuration, and verifies `garden tools`, `dsh --version` and a model turn through the portal.
After setup, `just demo` opens the Garden portal in your browser; if it cannot open one, it prints the portal URL.
If sign-in approval takes longer than 30 minutes, the demo stays running with everything else installed.
Retry from another terminal with the printed `garden login` command, then run `garden dsh-config` to finish dsh setup.
It installs into `~/.local/bin`, `~/.garden` and `~/.dsh` (under `%USERPROFILE%` on Windows).
Both installers supply Python and Node when needed.
Add the printed bin directory to PATH if your shell does not already include it.
The services run until Ctrl+C, which stops only the demo's child processes; the local Compose dependencies stay available for the next run.
Run `just demo-clean` to stop the demo processes and remove this clone's Compose containers, network and volumes.
That command keeps Garden tools, installs, the local Agent login and `.env`.
Run `just demo-uninstall` to try revoking the Agent login, stop the demo, remove the Docker image and files recorded in the Garden install manifest, and restore only user PATH entries that Garden added.
The recipe automatically drops local credentials if the portal cannot confirm sign-out, so it also recovers when the demo was already stopped or the installed Garden CLI is outdated or missing.
Run uninstall before stopping the demo if you want the portal to confirm sign-out; otherwise its server-side session remains active until it expires or is revoked in the portal.
When passing cleanup flags through Just, put `--` before the recipe name, for example `just -- demo-uninstall --yes --remove-env`.
It also removes dependency folders that the demo created, including `backend/.venv`, `agent/.venv` and `frontend/node_modules`.
Both cleanup commands show a preview and ask before changing anything; pass `--yes` to confirm or `--dry-run` to inspect without changing files or services.
The uninstall command preserves `.env` unless you separately confirm its removal with the prompt or `--remove-env`.
Repeated cleanup is safe when there is nothing left to remove.

For the web portal alone, use `just demo-web` as the second command.
It initializes `.env` and missing dependencies, migrates and seeds Fernhill Studio, and starts the API, worker and web app without model prompts or agent installation.
Open http://localhost:55173 and choose any seeded person.
Both commands use the real local embedding server if it answers, or start a small fake embedding server otherwise.
The fake gives repeatable vectors, so search works but ranks by shared words rather than meaning.

For unattended runs, explicitly select a seeded persona and either the fake model or the four upstream environment settings:

```sh
just demo --fake-model --non-interactive --persona 'Dev Admin'
```

`--persona` also accepts `Marcus Lee`, `Priya Nair` or `Lena Fischer`, and approves the actual CLI OIDC login through a headless Chromium browser.
This mode downloads Chromium if missing.
`--smoke` exits after verification instead of holding the stack open.
`--check-model` validates and saves only the model settings without starting the stack.
`--env-file PATH` (or `GARDEN_DEMO_ENV_FILE`) selects a separate portal environment file.
Shell `GARDEN_*` variables override that file.
`GARDEN_DEMO_API_PORT`, `GARDEN_DEMO_WEB_PORT`, `GARDEN_DEMO_EMBEDDING_PORT` and `GARDEN_DEMO_MODEL_PORT` override the loopback ports (55000, 55173, 55084 and 55085).
`GARDEN_DEV_POSTGRES_PORT`, `GARDEN_DEV_OIDC_PORT` and `COMPOSE_PROJECT_NAME` isolate Compose dependencies; set the database URL and OIDC issuer to match.
Automated runs must use a fresh database ending in `_test` and isolated HOME, `GARDEN_HOME`, `GARDEN_DSH_HOME` and `GARDEN_BIN_DIR`, then drop that database and stop their test Compose project afterwards.
For remote WSL 2 acceptance testing (`just wsl-accept` and direct `win-test-wsl` SSH), see [docs/wsl-testing.md](docs/wsl-testing.md).

## Development setup

`just setup` installs all dependencies explicitly, and `just up`, `just migrate`, `just seed` and `just dev` remain available for step-by-step development.
The pinned tool versions are in `.tool-versions`.
Install gitleaks 8.30.1 separately to run `just quick` or `just check`.

Use `just reset` to return to a clean seeded state.
It asks you to type `reset`, then drops and recreates the dev database named in `.env`, migrates and loads the demo data again.
It refuses a database whose name ends in `_test`.
It does not remove the files in `var/files`, which are stored by their SHA-256, so they stay on disk.

To run the browser tests as well, install Chromium once with `cd frontend && bunx playwright install chromium`.
`just check` runs the browser tests and needs it.

## Three-minute demo

The seeded people are below.
Each signed-in person also holds `employee`, which the table does not repeat.

| Name | Email | Department | Roles in the seed | Used for |
| --- | --- | --- | --- | --- |
| Marcus Lee | `marcus.lee@fernhill.example` | Design | none | claimant, and the agent's person |
| Priya Nair | `priya.nair@fernhill.example` | Design | manager | approves Design claims at the first step |
| Lena Fischer | `lena.fischer@fernhill.example` | Operations | finance | second-step approver, budgets, month close, starts knowledge batches |
| Dev Admin | `dev.admin@fernhill.example` | Operations | admin, manager | approves Operations claims, manages collections, approves knowledge batches |

The fake sign-in page lists these people, so you sign in with one click and type nothing.
Use a private window for each person, because each browser keeps one session.

1. **Claim flow (about one minute).**
   Sign in as Marcus Lee, open Claims, create a draft, add a line with its receipt and submit it.
   Sign in as Priya Nair, open Approvals, and approve the claim at the manager step.
   A claim above 500 USD then waits for a finance decision from Lena Fischer, and the same person cannot decide both steps.
2. **Budget variance (about 40 seconds).**
   Sign in as Lena Fischer and open Budgets, then Variance, to see every department.
   Sign in as Priya Nair and open the same page, and she sees only Design.
3. **An agent drafts a claim and is refused when it submits (about one minute).**
   On a terminal as Marcus Lee, after `uv tool install ./agent` and `garden login`:

   ```sh
   garden tools
   garden claims claim create --title "Client lunch, October" --json
   garden claims claim submit --claim-id <id from the output> --expected-version 1
   ```

   The `create` command makes a draft.
   `submit` is not a command for the agent, because the route is marked `tool: false` and certifying and submitting are person-only, so the command stops with an argument error.
   Through MCP, the same call returns `Tool not available`.
   The agent can add a claim line too, once it has uploaded the receipt with `garden files file upload --path <receipt> --json`.
   The person certifies and submits the claim in the browser.
4. **A gated month close in Budgets (about 40 seconds).**
   On a terminal as Lena Fischer, close last month, which the demo seed leaves open (here 2026-10):

   ```sh
   garden budgets month close --year-month 2026-10 --reason "October books final"
   ```

   The command prints a link and waits.
   Open the link in the browser, signed in as Lena Fischer, and approve the request on the confirmation page.
   The command then closes the month once, and `garden budgets month list` shows it.
   If nobody approves within ten minutes, the close does not run.
5. **Access-filtered policy search (about 40 seconds).**
   As Marcus Lee, search the expense policy:

   ```sh
   garden knowledge search run --query "receipts for claim lines"
   ```

   Then search for something that appears only in the finance procedures, such as `"month close procedure"`.
   Marcus Lee gets the expense policy and no finance procedure, because each collection's rules name the roles and departments that may read it.
   Lena Fischer, who holds `finance`, gets the finance procedure.

The demo seed adds twelve months of budget lines ending in the current month, and closes all but the last two of those months.
It also adds eight claims in every status, including "Render farm hardware" waiting for the finance step, and nine policy documents in two collections.

## Install the garden command with one command

The portal serves its own installer, so a person installs the `garden` command and dsh from the portal's address.
Run this on macOS or Linux, with the portal's address in place of `http://127.0.0.1:55000`:

```sh
curl -fsSL http://127.0.0.1:55000/api/agent/downloads/install.sh | GARDEN_API_URL=http://127.0.0.1:55000 bash
```

On Windows, run this in PowerShell:

```powershell
$env:GARDEN_API_URL = 'http://127.0.0.1:55000'; irm http://127.0.0.1:55000/api/agent/downloads/install.ps1 | iex
```

The installer fetches the files that `just agent-publish` puts in the portal's downloads folder, checks each one's SHA-256, and installs `garden` and `dsh`.
It signs you in last, and it prints `garden login` as the command to retry when sign-in does not finish.
The installers are in `agent/install/`, and [agent/README.md](agent/README.md) describes the package.

## Plug the MCP server into Claude Code

The MCP server runs as the person who signed in on this device, and it offers only the tools that person may use.
Install the command and sign in once:

```sh
uv tool install ./agent
garden login
```

Then add the server to Claude Code:

```sh
claude mcp add garden -e GARDEN_API_URL=http://127.0.0.1:55000 -- garden mcp
```

`garden` must be on the PATH of the process that starts it, which `uv tool install` arranges.
The `GARDEN_API_URL` variable is required, because the command has no default portal address.
The tools are named after the operation ids with underscores, such as `claims_claim_create`.
To install the skill files that tell an agent how to use the command, run `garden skills install`, which copies them to `~/.garden/skills`.

## Hosted MCP endpoint

Garden can also serve the same tools to hosted clients at `POST https://<portal>/api/agent/mcp` using MCP Streamable HTTP.
The endpoint is disabled by default; set `GARDEN_AGENT_MCP_ENABLED=true` to enable it.
Create an Agent login on the Agent logins page (`/agent/logins`), choose an expiry, and store the one-time `ag_` token as a secret in the agent platform.
Send it as `Authorization: Bearer ag_...` on every request.
The browser-made Agent login has the same agent permissions and confirmation gate as a `garden` command login, and can be revoked from that page.

The handler calls the backend on the loopback address of the port the request arrived on, so a port moved by `just demo` needs no setting.
Set `GARDEN_AGENT_MCP_API_BASE_URL` only when the backend cannot be reached at its own port on loopback, and list browser origins in the comma-separated `GARDEN_AGENT_MCP_ALLOWED_ORIGINS` setting when a browser client needs them.
Confirmation waits default to three per login and twenty in total; `GARDEN_AGENT_MCP_PENDING_PER_LOGIN` and `GARDEN_AGENT_MCP_PENDING_TOTAL` can lower these limits.
The total must stay below the 40-thread MCP worker pool.

Hosted file tools accept `{ "filename": "receipt.pdf", "content_type": "application/pdf", "data_base64": "..." }` instead of a local path.
The hosted handler never reads a path from its own filesystem, while stdio file arguments keep their local-path behavior.
See [ADR 0028](docs/adr/0028-hosted-mcp-endpoint.md) for the transport, security and confirmation details.

## Commands

Run `just` with no arguments to list them.

| Command | What it does |
| --- | --- |
| `just setup` | Creates `.env` from `.env.example` and installs the dependencies for the backend, the agent and the frontend. |
| `just demo-web` | Starts Postgres and the fake sign-in provider, migrates, seeds the demo data, then starts the API, the worker and the web app. |
| `just demo-clean` | Stops this clone's demo processes and removes its Compose containers, network and volumes. |
| `just demo-uninstall` | Revokes or drops the local Agent login and removes this clone's recorded install and demo artifacts. |
| `just demo-e2e` | Verify both demo commands with isolated test databases, ports and homes. |
| `just wsl-accept` | Runs the WSL/Linux demo acceptance harness (`preflight`, `browser-check` or `run`). |
| `just demo` | Set up the model, publish and install agents, sign in, verify garden and dsh, then run the portal. |
| `just up` | Starts Postgres and the fake sign-in provider in Docker Compose, and waits until they are healthy. |
| `just migrate` | Applies the Alembic migrations and creates the job queue tables when they are missing. |
| `just seed` | Loads Fernhill Studio and the seeded people. It is safe to run again. |
| `just dev` | Seeds, then runs the API with reload, the worker and the web app until Ctrl+C. |
| `just reset` | Drops and recreates the dev database after you type `reset`, then migrates and loads the demo data again. |
| `just models` | Downloads the pinned bge-m3 model into `var/models` and checks its SHA-256. |
| `just embedding-up` | Starts the local embedding server in Compose. It is not part of `just up`. |
| `just quick` | Runs the fast checks: backend format, lint and types, import contracts, the agent package, frontend types, lint, unit tests and colour rules, the static architecture checks, the API contract, secrets, doc links and the deny-list. |
| `just check` | Runs `just quick`, the backend and agent tests against Postgres, the browser tests, and the dependency audits. |
| `just test` | Runs the backend and agent tests against a `*_test` database in Postgres. |
| `just e2e` | Runs the browser tests against a fresh `garden_e2e` database. It needs Chromium and the fake sign-in provider. |
| `just api` | Regenerates the OpenAPI contract and the frontend client. Never edit those files by hand. |
| `just api-check` | Compares freshly generated API artifacts in temporary storage and fails if committed files are stale, without touching the working tree. |
| `just architecture-check` | Runs the static architecture checks (Shared, frontend, reporting contracts, authoring and agent architecture) without Postgres. |
| `just guardrail-test` | Runs the command-level permitted and prohibited guardrail fixture suite (`scripts/tests`). |
| `just new-module <name>` | Scaffolds a business module, registers it, and regenerates the contract and client. Add `--list` to start it with a paged list. |
| `just new-eval <task-id>` | Scaffolds a new agent eval task and unit test following the repo's grader standards. |
| `just hooks` | Installs the pinned lefthook and its commit hooks. Run it once after cloning. |
| `just backend-check`, `just agent-check`, `just frontend-check` | Run the format, lint and type checks of one part. |
| `just agent-build` | Builds `agent/dist/garden.pyz`, the zipapp the installer fetches. |
| `just agent-install-test` | Runs the installer unattended against the fake portal. It needs no network. |
| `just agent-dsh-bundle` | Builds the dsh bundles for Linux and Windows. It needs network access to the npm registry. |
| `just agent-publish` | Copies the installer files, the zipapp and the dsh bundles into `GARDEN_AGENT_DOWNLOADS_DIR`. |
| `just agent-e2e`, `just agent-e2e-serve` | Runs the full agent installer and confirmation end-to-end suite against an isolated portal (or holds it up for a hand test from Windows). |
| `just agent-eval [flags]` | Runs model trials or scripted reference trials, then writes a JSON summary and exports telemetry to OpenObserve when available. |
| `just agent-eval-login <harness>` | Creates and verifies the separate eval login for a native harness (`claude`, `codex`, `agy` or `opencode`). |
| `just eval-ui` | Starts or reuses local OpenObserve and opens its UI. Log in as `root@example.com`; its generated password is kept in the ignored `var/openobserve.env` file. |
| `just eval-dashboards` | Applies the checked-in OpenObserve dashboards and regression alert. |
| `just eval-down` | Stops OpenObserve while keeping its named data volume and generated password. |
| `just secrets-check` | Scans the committed git history reachable from the checked-out commit with gitleaks. |
| `just docs-check` | Checks that the relative links in the Markdown files point at real files and headings. |
| `just deny-check` | Fails when a file names a term on the deny-list. |
| `just backend-audit`, `just frontend-audit` | Audit the locked dependencies, with accepted advisories from `security/allowlist.txt`. |

## Agent evals

`just agent-eval` runs all registered tasks against the configured models by default.
Set `GARDEN_EVAL_UPSTREAM_URL` and `GARDEN_EVAL_MODELS` before a model run, and set `GARDEN_EVAL_UPSTREAM_KEY` when the upstream requires authentication.
`GARDEN_EVAL_MODELS` is a comma-separated allowlist, and `--model` selects ids from it.
The available options are:

| Option | Effect |
| --- | --- |
| `--reference` | Runs each selected task's `perfect` and `wrong` reference solutions without a model. |
| `--task <id>` | Selects a task; repeat the option to select several tasks. The default is every registered task. |
| `--harness <name>` | Selects the agent harness for a model run: `dsh` (the default), `claude`, `codex`, `agy` or `opencode`. |
| `--model <id>` | Selects a model for a model run; repeat the option to compare several. A harness other than `dsh` needs a full model id. |
| `--effort <level>` | Sets the reasoning effort, for a harness that takes one. |
| `--allow-same-family-judge` | Accepts a judge of the same model family as the tested model, and records that. |
| `--repeat <n>` | Sets trials per task and model. The default is `3`. |
| `--jobs <n>` | Sets the maximum number of concurrent model cells. The default is `2` for `dsh` and `1` for the other harnesses. |
| `--keep-failed` | Retains failed trial databases for inspection. |
| `--no-embedding` | Skips selected knowledge tasks that require the embedding service. |
| `--fake-embedding` | Uses an isolated deterministic embedder for reference runs; it requires `--reference`. |
| `--junitxml <path>` | Writes a JUnit report for a reference run; it requires `--reference`. |

`--harness`, `--model`, `--effort` and `--allow-same-family-judge` cannot be combined with `--reference`.
Tasks that grade answers with an LLM judge need `GARDEN_EVAL_JUDGE_URL`, `GARDEN_EVAL_JUDGE_KEY` and `GARDEN_EVAL_JUDGE_MODEL`, or `GARDEN_EVAL_JUDGE=claude` ([the judge settings](docs/agent-evals.md#the-judge)).
Read the [eval authoring guide](agent/evals/README.md) to add tasks, graders and reference solutions.
The [agent eval design](docs/agent-evals.md) shows the runner flow, the OpenObserve grid and a trial trace thread.

The `garden` command has these local commands: `login`, `logout`, `whoami`, `tools`, `mcp`, `skills install`, `dsh`, `dsh-config` and `dsh-launcher`.
Every other command comes from the contract, named after its operation id, such as `garden files file upload`.

## Ports

All of these bind to 127.0.0.1.

| Port | Service |
| --- | --- |
| 55000 | The API (uvicorn). |
| 55173 | The web app (Rsbuild dev server). It proxies `/api` and `/auth` to the API. |
| 55432 | Postgres 17 with pgvector. |
| 55081 | The fake OpenID Connect provider. |
| 55083 | The llama.cpp embedding server, when you run `just embedding-up`. |
| 55086 | OpenObserve UI and OTLP receiver for eval traces and agent telemetry, when you run `just eval-ui` or `just agent-eval`. |

Set `GARDEN_EVAL_OPENOBSERVE_PORT` to use another free loopback port when 55086 is occupied.

The fake sign-in provider shows a button for each seeded person, from `dev/oidc/login.html`, and the backend refuses it outside the `dev` environment.
Add a button there when you add a person to the seed.

## Known gaps

- The web-only demo leaves the model gateway off; the full demo configures and verifies it.
  When an upstream is configured, `/api/agent/model/v1/chat/completions` supports both non-streaming JSON replies and `stream: true` server-sent events.

## Where to read next

- [AGENTS.md](AGENTS.md) is the working guide for coding agents and people who change the code.
- [GLOSSARY.md](GLOSSARY.md) defines the domain words, and the terms to avoid.
- [docs/code-patterns.md](docs/code-patterns.md) shows how backend and frontend code is laid out.
- [docs/agent-api.md](docs/agent-api.md) explains the rules for routes agents can use.
- [docs/architecture-review.md](docs/architecture-review.md) maps each architecture rule to its enforcement and lists the ownership review questions.
- [docs/ui.md](docs/ui.md) covers the frontend shell, theme tokens and colour rules.
- [docs/adr/README.md](docs/adr/README.md) lists the architecture decisions.

## Licence

MIT. See [LICENSE](LICENSE).
