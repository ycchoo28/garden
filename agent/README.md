# The garden agent package

This folder holds the `garden` command-line tool, the MCP server it runs, the skills that teach agents to use it, and the installers that put it on a laptop.
It is a separate Python project.
It never imports the portal backend.
The backend depends on it for the hosted MCP transport, the trace contract and the shared sizes in `garden.limits`.

## What is in here

- `src/garden/`: the package.
  - `cli/` routes built-in commands and compiles the contract into command flags.
  - `engine/` owns HTTP calls, contract caching, tool discovery and confirmation waits.
  - `auth/` owns browser login, PKCE, the loopback listener and credential storage.
  - `dsh/` owns model configuration, offline fallback, launchers and process execution.
  - `mcp/` serves tools over stdio, and over stateless Streamable HTTP for the portal's hosted endpoint.
  - `shared/` holds settings, errors, JSON guards and terminal output.
  - `skills/` holds the `SKILL.md` files that ship inside the package.
- `evals/`: the agent evals (see its README). They are not packaged.
- `tests/`: all agent test code.
  - `tests/unit/<package>/`: the process-level tests, one folder per package of `src/garden/` and `unit/install/` for the installers. Many run against `tests/shared/fake_portal.py`, a small stand-in for the portal.
  - `tests/shared/`: test-only helpers shared by the other kinds of test (see its README).
  - `tests/e2e/`: the end-to-end run (`just agent-e2e`) and its model-step tests.
  - `tests/evals/`: the tests of the eval code.
  - `tests/architecture/`: the static checks, including the rule that product code never imports eval or test code.
- `install/install.sh` and `install/install.ps1`: the installers.
- `install/dsh/cordis.patch.yml`: the template for dsh's home patch. `garden dsh-config` fills it in from the portal.
- `scripts/build_zipapp.py`: builds `dist/garden.pyz`, the one file the portal serves.
- `scripts/build_dsh_bundle.py`: builds the dsh bundles from `install/dsh/package.json` and its lockfile.

## Commands

Run these from the repository root.

- `just agent-check`: format, lint, strict types and package import boundaries.
  `just check` runs it, and `just test` runs the agent tests.
  Architecture tests enforce public subpackage imports and explicit exports.
- `just agent-build`: builds `agent/dist/garden.pyz`.
- `just agent-install-test`: runs the installer unattended against the fake portal. It needs no network.
- `just agent-dsh-bundle`: builds both dsh bundles. It needs Node.js, npm and network access to the npm registry.
- `just agent-publish`: builds the zipapp, reuses any dsh bundle already built, and copies the files into `GARDEN_AGENT_DOWNLOADS_DIR`, which the portal serves. The default is `backend/var/agent-downloads`.

Inside `agent/`, `uv run pytest tests` runs the tests on their own.

## Commands the person sees

- `garden login`, `garden whoami`, `garden logout`: sign in through the browser, check the login, and end this device's login.
- `garden tools`: list the tools this person may use. `--json` gives the raw list.
- `garden mcp`: the MCP server over stdio.
- `garden skills install [--to <folder>]`: copies the skills into `~/.garden/skills` by default, or into the given folder, for agents that read them.
- `garden dsh [args]`: runs dsh with the portal's model and the `garden` MCP server.
- `garden dsh-config`: writes dsh's model patch from the portal's default model, then stops.
- `garden dsh-launcher --to <path> --garden <path>`: writes the `dsh` launcher. The installers run it once.

## When the contract changes

- Every reply from the portal, failed ones too, names the contract version, and a new one refreshes the tools.
  A failed request is never sent again.
- Before a tool call goes to the portal, `garden mcp` checks it against the tool's current input schema.
  A call that does not fit gets a tool error with the invalid fields and that schema.
- `garden mcp` declares `listChanged` and sends `notifications/tools/list_changed` when the tool list differs from the one it gave out.
  The hosted endpoint keeps no session, so it declares no such thing.
  Whether a client reads the list again is up to the client.
- When a critical tool call waits for confirmation, `garden mcp` sends the confirmation link as a log notification while waiting and also appends call notices after the tool result so clients that ignore log notifications (such as dsh) still show it.
- Portal problem errors carry a stable `code` (ADR 0032 rule 13), shown beside the title in terminal output (`error: <title> [<code>]`) and included in CLI JSON and MCP tool errors.

## Downloads and text encoding

- A reply that is a file, such as from `files.file.read`, is saved on this computer, and the result is its path, content type, size and SHA-256.
  It goes into the working folder, or where `--out <path>` says for a command, and an existing file is never overwritten.
  The portal's file name is cut to one plain name.
- The hosted endpoint never writes a file. It returns the reply as text, which changes bytes that are not UTF-8.
- `garden mcp` reads and writes UTF-8 whatever the system's encoding is, and writes its messages as ASCII.

## Sign-in and where secrets go

- `garden login` opens the browser, or prints the link with `--no-open`.
- The login is stored in the OS keychain (`keyring`), under the service `garden` and the portal address.
- `GARDEN_SECRET_STORE=file:<path>` replaces the keychain with a plain JSON file.
  It prints a warning, and it exists for tests only.
- No token is written into the repository, the installer, or the dsh patch.
  The dsh patch names the environment variable that holds the login (`GARDEN_AGENT_MODEL_TOKEN`), and `garden dsh` sets it for dsh's process only.

## The model

- The model is the portal's.
  dsh calls `/api/agent/model/v1` with the person's Agent login, and the portal calls the upstream model with its own key.
  No laptop gets the upstream key or address.
- `GET /api/agent/model/v1/models` returns the models the gateway forwards, and a top-level `default` that names the one dsh uses.
  `default` is null when no model is allowed.
- The patch names one provider, `garden-portal`, whose `baseURL` is `<portal>/api/agent/model/v1`.
  It also sets `toolCallTimeoutMs: 660000` (11 minutes) on the `mcp-garden` server row (and adds it when rendering older templates), so dsh does not cancel a critical tool call waiting for confirmation after its 60-second default.
- Each `garden dsh` start refreshes the patch from the portal.
  When the portal cannot be reached, the last patch stays and a warning says so.
  A refusal from the portal stops dsh and asks the person to run `garden login`.

## Configuration

- `GARDEN_API_URL` is the portal's address. The installer writes it into `config.json`, so `garden` runs without it afterwards.
- `GARDEN_HOME` is the folder for the CLI's files, and it defaults to `~/.garden`.
- `GARDEN_DSH_HOME` is dsh's home, and it defaults to `~/.dsh`.

## Packaging and installers

- The runtime is the standard library plus two pinned dependencies: `keyring` for the keychain and `opentelemetry-api` for trace context.
- `just agent-build` writes `dist/garden.pyz`, a zipapp that vendors those dependencies.
- The installer reads the portal's manifest at `GET /api/agent/manifest`, which needs no sign-in.
  It fetches `garden.pyz`, the dsh bundle for its platform and `dsh-config.yml`, and checks each SHA-256 before it installs anything.
- `install.sh` needs only curl, and it gets Python 3.12 through uv when no suitable Python is present.
  `GARDEN_PYTHON` names another Python 3.12 to use instead.
- `install.ps1` does the same for Windows PowerShell 5.1 and PowerShell 7, with `tar.exe` for the bundle.
- Sign-in is the last step.
  If it fails, the CLI, dsh and the skills stay installed, and the message names `garden login` as the one command to retry.
- Node.js runs dsh.
  Both installers fetch a checksum-verified Node 26.13.0 into Garden's home when Node is missing or older than version 24.

To install from a portal, the one-liners set the portal's address first, as the Get started page shows.

macOS and Linux:

```
curl -fsSL https://<portal>/api/agent/downloads/install.sh | GARDEN_API_URL=https://<portal> bash
```

Windows PowerShell:

```
$env:GARDEN_API_URL = 'https://<portal>'; irm https://<portal>/api/agent/downloads/install.ps1 | iex
```

## Tests

- `unit/dsh/test_dsh.py`: the launcher text, the patch contents, the default model following the portal, a portal that cannot be reached keeping the last patch, and a refusal stopping dsh.
- `unit/install/test_install.py`: a zipapp built from the source and a stand-in dsh bundle, served with the manifest, installed unattended, then signed in and checked. It also checks the text of both installers, since `pwsh` is not part of CI.

The installer tests build the zipapp from the source under the test interpreter, so they need no network.
The full vendored build (`just agent-build`) needs the package index for its Windows pass.

## Not covered by the tests

- `install.ps1` is not run by the tests. A Windows machine needs a hand run before a release.
- The dsh bundles are large, and they have not been slimmed.
- The format of dsh's `.credentials.yaml` is not verified.
