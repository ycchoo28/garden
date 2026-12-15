"""The OpenCode adapter.

`opencode run` against a private server that `opencode_turn.py` starts inside the trial's sandbox.
HOME and every XDG folder are the trial's own, and the config is generated there. The shared
background service of an everyday OpenCode is never used.

OpenCode counts cached input apart from `input` and reasoning apart from `output`, so the total is
all of them added. `step_finish` has one response's tokens but can leave out the last one, so the
session totals at the end correct the sum.

Provider sign-in has only been built from OpenCode's own commands: it has not run with an account.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import cast

from evals.harnesses.base import (
    Cost,
    FinalAnswer,
    HarnessError,
    HarnessEvent,
    McpServers,
    TokenUsage,
    ToolCall,
)
from evals.harnesses.logins import Login
from evals.harnesses.native import (
    MCP_SERVER,
    MCP_TOOL_TIMEOUT_SECONDS,
    NativeHarness,
    Turn,
    TurnSpec,
    provider_error,
)
from tests.shared.transcript import StepFailed

# In the format of `opencode auth export`, which `opencode auth import` reads.
_CREDENTIALS = ".garden-eval/credentials.json"
_PROMPT = ".garden-eval/prompt.txt"
_CONFIG = ".config/opencode/opencode.json"
_DATABASE = ".local/share/opencode/opencode.db"
_TURN_SCRIPT = Path(__file__).with_name("opencode_turn.py")
# Nobody can answer a question, the web is part of no task, and a subagent's work would be
# missing from the events.
_DENIED_TOOLS = ("question", "webfetch", "websearch", "subagent")


def _folders(home: Path) -> dict[str, str]:
    return {
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
    }


def stored_credentials(home: Path) -> list[dict[str, object]]:
    """What `opencode auth export` would print, read from the database itself.

    A trial that a budget killed cannot run the command, and must not lose a refreshed token.
    """
    database = home / _DATABASE
    if database.is_symlink() or not database.is_file():
        return []
    with (
        contextlib.suppress(sqlite3.Error, ValueError),
        contextlib.closing(sqlite3.connect(database, timeout=5)) as connection,
    ):
        rows = connection.execute(
            "SELECT id, integration_id, label, active, value FROM credential "
            "WHERE integration_id IS NOT NULL ORDER BY time_created, id"
        ).fetchall()
        return [
            {
                "id": row[0],
                "integrationID": row[1],
                "label": row[2],
                "active": bool(row[3]),
                "value": json.loads(row[4]),
            }
            for row in rows
        ]
    return []


def _object(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _objects(value: object) -> list[dict[str, object]]:
    return [_object(item) for item in cast(list[object], value)] if isinstance(value, list) else []


def _count(value: object) -> int:
    return int(value) if isinstance(value, int | float) and value > 0 else 0


def _tokens(value: object) -> TokenUsage:
    tokens = _object(value)
    cache = _object(tokens.get("cache"))
    return TokenUsage(
        input=_count(tokens.get("input")) + _count(cache.get("write")),
        cached=_count(cache.get("read")),
        output=_count(tokens.get("output")),
        reasoning=_count(tokens.get("reasoning")),
    )


def _error(error: dict[str, object]) -> HarnessError:
    kind = str(error.get("type") or "unknown")
    status = error.get("status")
    message = str(error.get("message") or kind)
    body = str(_object(error.get("response")).get("body") or "")
    said = f"{message} {body}".strip()
    if kind == "provider.no-route":
        return HarnessError(f"model refused: {message}", infrastructure=True, stops_run=True)
    if kind == "provider.auth":
        status = 401
    elif kind == "provider.quota":
        status = 402
    found = provider_error(status if isinstance(status, int) else None, said[:500], name="opencode")
    # The provider refused what the agent sent, or the agent's own step failed.
    if kind in ("provider.invalid-request", "provider.content-filter") or kind.startswith(
        ("compaction.", "permission.", "tool.")
    ):
        return replace(found, infrastructure=False)
    return found


class OpenCodeEvents:
    """Read `opencode run --format=json` and the lines `opencode_turn.py` adds."""

    def __init__(self) -> None:
        self._counted = TokenUsage()
        self._answer_message: object = None
        self._answer = ""

    def __call__(self, line: str) -> list[HarnessEvent]:
        try:
            event = _object(cast(object, json.loads(line)))
        except json.JSONDecodeError:
            return []
        part = _object(event.get("part"))
        match event.get("type"):
            case "eval.mcp":
                servers = event.get("servers")
                names = cast(list[str], servers) if isinstance(servers, list) else []
                return [McpServers(tuple(names))]
            case "eval.failed":
                return [HarnessError(str(event.get("message")), infrastructure=True)]
            case "text":
                self._add_text(part)
            case "tool_use":
                return [self._tool_call(part)]
            case "step_finish":
                used = _tokens(part.get("tokens"))
                if used.total:
                    self._counted = self._counted + used
                    return [used]
            case "error":
                return [_error(_object(event.get("error")))]
            case "eval.sessions":
                return self._end(_objects(event.get("sessions")))
            case _:
                pass
        return []

    def _add_text(self, part: dict[str, object]) -> None:
        """Keep the text of the latest response, which can have several parts."""
        message, text = part.get("messageID"), str(part.get("text") or "")
        joined = f"{self._answer}\n\n{text}" if message == self._answer_message else text
        self._answer, self._answer_message = joined, message

    def _tool_call(self, part: dict[str, object]) -> ToolCall:
        name = str(part.get("tool") or "")
        # An MCP tool is named `<server>_<tool>`.
        if name.startswith(f"{MCP_SERVER}_"):
            name = f"mcp__{MCP_SERVER}__{name.removeprefix(f'{MCP_SERVER}_')}"
        return ToolCall(name, _object(part.get("state")).get("input"))

    def _end(self, sessions: list[dict[str, object]]) -> list[HarnessEvent]:
        events: list[HarnessEvent] = []
        total = sum((_tokens(session.get("tokens")) for session in sessions), TokenUsage())
        if total.total and total != self._counted:
            events.append(total - self._counted)
            self._counted = total
        # A subscription has no prices, and then the cost is zero: it is unknown, not free.
        costs = [session.get("cost") for session in sessions]
        cost = sum(float(value) for value in costs if isinstance(value, int | float))
        if cost > 0:
            events.append(Cost(cost))
        if any(
            session.get("outcome") == "succeeded" and not session.get("parentID")
            for session in sessions
        ):
            events.append(FinalAnswer(self._answer.strip()))
        return events


class OpenCodeHarness(NativeHarness):
    name = "opencode"
    program = "opencode"
    # A provider sign-in renews its tokens, so one holder at a time.
    max_jobs: int | None = 1

    def check_model(self, model: str) -> None:
        provider, _, name = model.partition("/")
        if not provider or not name or model.endswith("latest"):
            raise StepFailed(
                f"`{model}` is not a full OpenCode model id. Name provider/model, such as "
                "anthropic/claude-haiku-5-5, and the effort with --effort."
            )

    def check_effort(self, effort: str) -> None:
        # Each model has its own variants. OpenCode refuses one it does not have.
        if not re.fullmatch(r"[a-z]+", effort):
            raise StepFailed(
                f"`{effort}` is not an OpenCode effort. Name one of the model's variants."
            )

    def turn(self, spec: TurnSpec) -> Turn:
        servers: dict[str, object] = {}
        if spec.mcp is not None:
            servers[MCP_SERVER] = {
                "type": "local",
                "command": [spec.mcp.command, *spec.mcp.args],
                "environment": spec.mcp.env,
                # Otherwise the model calls MCP tools from scripts it writes.
                "codemode": False,
                "timeout": {
                    "startup": 60_000,
                    "catalog": 60_000,
                    "execution": MCP_TOOL_TIMEOUT_SECONDS * 1000,
                },
            }
        config = {
            "update": "disable",
            "share": "disabled",
            "snapshots": False,
            "permissions": [
                {"action": tool, "resource": "*", "effect": "deny"} for tool in _DENIED_TOOLS
            ],
            "mcp": {"servers": servers},
        }
        prompt = spec.prompt
        if spec.system_prompt is not None:
            prompt = f"{spec.system_prompt}\n\n{prompt}"
        model = f"{spec.model}#{spec.effort}" if spec.effort else spec.model
        return Turn(
            args=[
                "run",
                "--format=json",
                # The sandbox around the harness is the boundary, and nobody can answer a prompt.
                "--auto",
                # Without a title, OpenCode asks a model for one.
                "--title=eval",
                f"--model={model}",
            ],
            env={
                **_folders(spec.home),
                "GARDEN_EVAL_PROMPT_FILE": str(spec.home / _PROMPT),
                "GARDEN_EVAL_CREDENTIALS_FILE": str(spec.home / _CREDENTIALS),
                "GARDEN_EVAL_MCP_SERVERS": ",".join(servers),
            },
            parse=OpenCodeEvents(),
            files={_CONFIG: json.dumps(config), _PROMPT: prompt},
            wrapper=(_TURN_SCRIPT,),
        )

    def refreshed_login(self, home: Path, login: Login) -> Login:
        if _CREDENTIALS not in login.files:
            return login
        latest = {entry["id"]: entry for entry in stored_credentials(home)}
        # Only the login's own credentials, whatever else the trial stored.
        before = cast(list[dict[str, object]], json.loads(login.files[_CREDENTIALS]))
        kept = [latest.get(entry["id"], entry) for entry in before]
        return Login(env=login.env, files={**login.files, _CREDENTIALS: json.dumps(kept)})

    def create_login(self, *, api_key: bool) -> Login:
        if api_key:
            raise StepFailed(
                "OpenCode asks for an API key itself. Run the command without --api-key and "
                "choose the provider."
            )

        def read(home: Path) -> str:
            credentials = stored_credentials(home)
            if not credentials:
                raise StepFailed("OpenCode stored no credential, so nothing was saved.")
            return json.dumps(credentials)

        # Without --standalone, the login would go to the everyday background service.
        stored = self.run_login(
            ["auth", "login", "--standalone"],
            env={
                "XDG_CONFIG_HOME": "~/.config",
                "XDG_DATA_HOME": "~/.local/share",
                "XDG_STATE_HOME": "~/.local/state",
                "XDG_CACHE_HOME": "~/.cache",
            },
            read=read,
        )
        return Login(files={_CREDENTIALS: stored})
