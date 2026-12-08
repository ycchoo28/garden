"""The Codex adapter.

`codex exec --json` with a generated `config.toml` in the trial's `CODEX_HOME`, no saved session,
and web search, project instructions, skills, subagents and account features off.

Tokens are input and output; cached input and reasoning are already inside them. Codex reports
usage once, when the turn completes, so its token budget can only act then. It never lists its
MCP servers, so a trial is recorded as unverified; a call to any other server ends the trial.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import cast

from tests.evals.harnesses.base import (
    FinalAnswer,
    HarnessError,
    HarnessEvent,
    McpServers,
    TokenUsage,
    ToolCall,
)
from tests.evals.harnesses.environment import base_environment
from tests.evals.harnesses.logins import Login
from tests.evals.harnesses.native import (
    MCP_SERVER,
    MCP_TOOL_TIMEOUT_SECONDS,
    NativeHarness,
    Turn,
    TurnSpec,
    paste_secret,
    provider_error,
)
from tests.shared.transcript import StepFailed

_API_KEY_ENV = "CODEX_API_KEY"
_AUTH_FILE = ".codex/auth.json"
_MODEL_ID = re.compile(r"(?:gpt-|o)\d[\w.-]*")
# What could add tools, instructions or MCP servers from the account or the machine.
_FEATURES_OFF = (
    "apps",
    "browser_use",
    "computer_use",
    "goals",
    "hooks",
    "image_generation",
    "memories",
    "plugins",
    "remote_plugin",
    "skill_mcp_dependency_install",
    "skill_search",
    "tool_suggest",
)
# Codex reports these as calls to the server the agent named, loaded or not.
_RESOURCE_TOOLS = ("list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource")
_STATUS = re.compile(r"(?:unexpected status|last status:) (\d{3})")
_LOGIN_FAILED = re.compile(
    r"token could not be refreshed|sign in again|not logged in|missing bearer", re.IGNORECASE
)
_OUT_OF_CREDITS = re.compile(
    r"usage limit|out of credits|spend (cap|limit)|quota exceeded|insufficient_quota"
    r"|upgrade to (plus|pro)",
    re.IGNORECASE,
)
# The provider refused what the agent sent or wrote.
_AGENT_CAUSED = re.compile(r"context window|invalid_prompt|content_filter", re.IGNORECASE)


def _object(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _toml(value: object) -> str:
    """One TOML value. A JSON string, number, boolean or array of them is also TOML."""
    if isinstance(value, dict):
        items = cast(dict[str, object], value).items()
        return "{" + ", ".join(f"{json.dumps(key)} = {_toml(item)}" for key, item in items) + "}"
    return json.dumps(value, ensure_ascii=False)


def _error(message: str) -> HarnessError:
    """Codex reports only a text, so the status and reason are read from it."""
    if _OUT_OF_CREDITS.search(message):
        return HarnessError(f"quota exhausted: {message}", infrastructure=True, stops_run=True)
    found = _STATUS.search(message)
    status = int(found[1]) if found else None
    if _LOGIN_FAILED.search(message):
        status = 401
    if _AGENT_CAUSED.search(message):
        return HarnessError(message, infrastructure=False)
    return provider_error(status, message, name="codex")


class CodexEvents:
    """Read the lines of `codex exec --json` for one turn."""

    def __init__(self) -> None:
        self._calls: set[str] = set()
        self._answer = ""

    def __call__(self, line: str) -> list[HarnessEvent]:
        try:
            event = _object(cast(object, json.loads(line)))
        except json.JSONDecodeError:
            return []
        kind = str(event.get("type"))
        if kind.startswith("item."):
            return self._item(_object(event.get("item")), kind)
        if kind == "turn.completed":
            usage = _object(event.get("usage"))
            total = sum(
                value
                for key in ("input_tokens", "output_tokens")
                if isinstance(value := usage.get(key), int)
            )
            answered: list[HarnessEvent] = [FinalAnswer(self._answer)]
            return [TokenUsage(total), *answered] if total else answered
        if kind == "turn.failed":
            return [_error(str(_object(event.get("error")).get("message") or "the turn failed"))]
        # A bare `error` event is a retry, or is repeated by `turn.failed`.
        return []

    def _item(self, item: dict[str, object], event: str) -> list[HarnessEvent]:
        kind = str(item.get("type"))
        if kind == "agent_message":
            self._answer = str(item.get("text") or "")
            return []
        if kind == "error":
            message = str(item.get("message") or "")
            if message.startswith("model rerouted:"):
                return [HarnessError(message, infrastructure=True)]
            return []
        if kind == "reasoning":
            return []
        # Counted when it starts, so that a budget stops a call that hangs.
        identity = str(item.get("id"))
        if identity in self._calls or (kind == "todo_list" and event == "item.completed"):
            return []
        self._calls.add(identity)
        if kind == "mcp_tool_call":
            server, tool = str(item.get("server")), str(item.get("tool"))
            if tool in _RESOURCE_TOOLS:
                return [ToolCall(tool, item.get("arguments"))]
            call = ToolCall(f"mcp__{server}__{tool}", item.get("arguments"))
            if server != MCP_SERVER:
                return [call, McpServers((MCP_SERVER, server))]
            return [call]
        if kind == "command_execution":
            return [ToolCall("shell", {"command": item.get("command")})]
        if kind == "file_change":
            return [ToolCall("apply_patch", {"changes": item.get("changes")})]
        return [ToolCall(kind, item.get("query"))]


class CodexHarness(NativeHarness):
    name = "codex"
    program = "codex"
    efforts = ("low", "medium", "high", "xhigh", "max", "ultra")
    test_model: str | None = "gpt-6-luna"
    # Codex replaces its refresh token, so one holder at a time.
    max_jobs: int | None = 1

    def check_model(self, model: str) -> None:
        if not _MODEL_ID.fullmatch(model) or model.endswith("-latest"):
            raise StepFailed(
                f"`{model}` is not a full OpenAI model id. Name one such as gpt-6-luna, and set "
                "the reasoning effort with --effort."
            )

    def turn(self, spec: TurnSpec) -> Turn:
        config_home = spec.home / ".codex"
        settings: dict[str, object] = {
            "cli_auth_credentials_store": "file",
            "check_for_update_on_startup": False,
            "web_search": "disabled",
            "project_doc_max_bytes": 0,
            # The agent's shell needs no provider key.
            "shell_environment_policy": {"exclude": [_API_KEY_ENV]},
            "analytics": {"enabled": False},
            "feedback": {"enabled": False},
            "history": {"persistence": "none"},
            "skills": {"bundled": {"enabled": False}, "include_instructions": False},
            # `codex exec` does not report what a subagent does, so budgets would miss it.
            "agents": {"enabled": False},
            "features": dict.fromkeys(_FEATURES_OFF, False),
        }
        if spec.effort:
            settings["model_reasoning_effort"] = spec.effort
        if spec.mcp is not None:
            settings["mcp_servers"] = {
                MCP_SERVER: {
                    "command": spec.mcp.command,
                    "args": list(spec.mcp.args),
                    "env": spec.mcp.env,
                    # A server that does not start ends the turn.
                    "required": True,
                    "startup_timeout_sec": 60,
                    "tool_timeout_sec": MCP_TOOL_TIMEOUT_SECONDS,
                }
            }
        prompt = spec.prompt
        if spec.system_prompt is not None:
            prompt = f"{spec.system_prompt}\n\n{prompt}"
        return Turn(
            args=[
                "exec",
                "--json",
                "--strict-config",
                "--ephemeral",
                "--skip-git-repo-check",
                "--ignore-rules",
                # The sandbox around the harness is the boundary.
                "--dangerously-bypass-approvals-and-sandbox",
                f"--model={spec.model}",
                "--",
                prompt,
            ],
            env={"CODEX_HOME": str(config_home)},
            parse=CodexEvents(),
            files={
                ".codex/config.toml": "".join(
                    f"{name} = {_toml(value)}\n" for name, value in settings.items()
                )
            },
        )

    def create_login(self, *, api_key: bool) -> Login:
        if api_key:
            return Login(env={_API_KEY_ENV: paste_secret("Paste the OpenAI API key")})
        program = self._program()
        if program is None:
            raise StepFailed("codex is not installed.")
        with tempfile.TemporaryDirectory(
            prefix="garden-eval-login-", dir=self.trial_parent
        ) as folder:
            config_home = Path(folder) / ".codex"
            config_home.mkdir(mode=0o700)
            subprocess.run(
                [
                    str(program),
                    "login",
                    "--device-auth",
                    '--config=cli_auth_credentials_store="file"',
                ],
                env={
                    **base_environment(self.environ),
                    "HOME": folder,
                    "CODEX_HOME": str(config_home),
                },
                check=False,
            )
            try:
                auth = (Path(folder) / _AUTH_FILE).read_text(encoding="utf-8")
            except OSError as error:
                raise StepFailed("Codex saved no credential file, so nothing was kept.") from error
        return Login(files={_AUTH_FILE: auth})
