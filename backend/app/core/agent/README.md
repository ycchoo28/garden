# Agent (core)

## What it owns

- The approval, creation and management of Agent logins from the browser: a person starts a CLI login in a terminal or creates an Agent login in the browser for a hosted agent, and can list and sign out their own logins.
  The login's records and token exchange are owned by `users` (see [users](../users/README.md)).
- The confirmation gate (ADR 0012): a critical action called with an Agent login runs only after the person confirms that exact request in the browser.
  Its one table is `confirmation`.
- The model gateway (ADR 0024): an OpenAI-compatible API for Agent logins, which forwards each chat call to the configured upstream model.
  The gateway answers only for models on its allowlist and counts each person's usage.
  Its usage rows are in `usage`.
- The installer's files: the manifest and the public downloads (`garden.pyz`, the dsh bundles, the dsh config and the installers), from the folder `GARDEN_AGENT_DOWNLOADS_DIR`.
- Limits per person: a requests-per-minute limit per Agent login and a tokens-per-day allowance per person, reset at midnight UTC.
- Schema: `agent`, tables `confirmation` and `usage`.
  Prompts and completions are never stored.

## Interface

Import from `app.core.agent` only: `router`, `ROLES`, `PERMISSIONS`, `confirm_agent_action`, `ConfirmAction`, `CONFIRMATION_HEADER` and `get_upstream_transport`, which tests use to pass a fake upstream.

- `GET /api/agent/manifest` (no sign-in): the files the installer fetches, each with its URL, size and SHA-256.
- `GET /api/agent/downloads/{name}` (no sign-in): one public file, by plain file name.
  Only the names in `PUBLIC_DOWNLOADS` are served, and a name that is not one of them answers 404.
- `GET /api/agent/cli/authorize` (no sign-in): starts a CLI login and redirects the browser to the identity provider.
- `POST /api/agent/cli/approvals` (no sign-in): finishes a CLI login with the code and the PKCE verifier, and answers the token once.
- `GET /api/agent/my-logins` (`agent.logins.view`): the caller's Agent logins, newest first.
- `POST /api/agent/my-logins` (`agent.logins.create`, browser only): creates an Agent login for a hosted agent and answers its token once.
- `POST /api/agent/my-logins/{login_id}/sign-out` (`agent.logins.revoke`, browser only): revokes one of the caller's Agent logins.
- `DELETE /api/agent/cli/token` (`users.self`, Agent login only): ends the Agent login this call was made with. `garden logout` calls it.
- `GET /api/agent/my-confirmations/{confirmation_id}` (`users.self`): one confirmation and its status.
  The CLI polls it after a 428, and only the person who asked may read it.
- `POST /api/agent/my-confirmations/{confirmation_id}/decision` (`agent.confirmations.decide`, browser only): approves or rejects a pending confirmation.
- `GET /api/agent/model/v1/models` (`agent.model.use`): the models the gateway forwards, and `default` when a default model is configured.
- `POST /api/agent/model/v1/chat/completions` (`agent.model.use`): an OpenAI chat completion for a model on the allowlist, returning JSON or `text/event-stream` when `stream: true`.
- `GET /api/agent/model/my-usage` (`agent.model_usage.view`): the caller's requests and tokens today, with the daily allowance.
- `POST /api/agent/mcp` (Agent login bearer token): the hosted MCP endpoint over stateless Streamable HTTP, off unless `GARDEN_AGENT_MCP_ENABLED` is set (ADR 0028).

Critical routes declare a `ConfirmAction` parameter with `confirm_agent_action(...)` and await it first in the handler.
FastAPI has by then checked the sign-in, the permission and the request, so an invalid request answers 401, 403 or 422 and asks for no approval.
Today these are the file delete, the claim withdrawal, the budget month close, the batch undo and the document erase (`knowledge.document.erase`, which is also person-only).
A critical route answers 428 "Confirmation Required" to an Agent login until the person confirms that exact call.
The 428 names the confirmation id and a URL to open, which is `{public_url}/agent/confirmations/{id}` in the web app.

## Key decisions

- Only agent requests pass through the gate.
  Browser requests are not checked.
- The first agent attempt without a confirmation id creates a pending row and answers 428 with its id.
  The person approves it in the browser, and the agent retries with the `X-Garden-Confirmation` header.
- A confirmation is bound to the person, the Agent login, the operation, the method, the target and a digest of the body, and it works once.
  It expires after ten minutes.
- An Agent login never holds `agent.confirmations.decide`, `agent.logins.create` or `agent.logins.revoke`, so an agent cannot confirm its own request, create a new login or sign out its person's logins.
- The person reads a summary of the request before deciding, cut at 2000 characters.
- The approval of a CLI login redirects only to a loopback callback (`127.0.0.1`), so the code never leaves the person's machine.
  The check lives in `users`.
- The model gateway counts usage only.
  The limits are checked before a request is forwarded, and a request over the per-minute limit answers 429 with `Retry-After: 60`.
- A failed upstream call is still recorded, with status `upstream_error`.
- With no upstream configured the gateway answers 503.
- When `stream: true` is passed, the gateway requests `stream_options: {"include_usage": true}` from the upstream, relays the server-sent events unchanged and records the token counts when the stream finishes.
- Token counts that are not whole numbers count as zero.
- `default` is a name the gateway resolves to `GARDEN_AGENT_MODEL_DEFAULT` before its allowlist check, and the upstream receives the real model name.
  The default must be on the allowlist, and `default` cannot be on it.
- The downloads need no sign-in, because the installer fetches them before a person has a login.
  They are plain files in one folder, and a missing folder offers no files, which is not an error.
