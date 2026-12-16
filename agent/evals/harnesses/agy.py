"""The agy (Antigravity CLI) adapter.

`agy --print --output-format=stream-json` with a trial HOME. agy has no option for another config
folder, so its settings and MCP config are generated at their fixed places under HOME.

agy leaves cached input out of `input_tokens` and counts thinking inside `output_tokens`, so the
total is input, cache reads and output. Each model response reports its usage, and `result`
repeats the sum. It does not list its MCP servers, so a trial is recorded as unverified; an answer
from any other server ends the trial. It has no setting that turns off its `search_web` tool.

Its Google sign-in has only been built from agy's own options: it has not run with an account.
"""

from __future__ import annotations

import json
import re
from typing import cast

from evals.harnesses.base import (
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
    paste_secret,
    provider_error,
)
from tests.shared.transcript import StepFailed

_API_KEY_ENV = "GEMINI_API_KEY"
_TOKEN_FILE = ".gemini/antigravity-cli/antigravity-oauth-token"
_SETTINGS_FILE = ".gemini/antigravity-cli/settings.json"
_MCP_FILE = ".gemini/config/mcp_config.json"
_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# A full id names a version, such as gemini-3.8-flash.
_MODEL_ID = re.compile(r"[a-z]+(?:-[a-z]+)*-\d[\w.-]*")
_ENV = {
    "AGY_CLI_DISABLE_AUTO_UPDATE": "1",
    # Its default retries a refused request for minutes, past a task's time budget.
    "AGY_CLI_MODEL_API_MAX_RETRIES": "2",
    # Without this agy prefers the desktop keyring, where the everyday login is.
    "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
}
# `Error 429, Message: ...` with an API key, `RESOURCE_EXHAUSTED (code 429): ...` with a sign-in.
_STATUS = re.compile(r"\b(?:Error |\(code )(\d{3})\b")
_LOGIN_FAILED = re.compile(
    r"authentication (failed|required|timed out)|not logged in|UNAUTHENTICATED|API_KEY_INVALID",
    re.IGNORECASE,
)
# Limits that last for hours or days. A limit per minute is a passing 429.
_QUOTA_EXHAUSTED = re.compile(
    r"quota reached|usage limit reached|exhausted your|exceeded your current quota|PerDay"
    r"|QUOTA_EXHAUSTED|credits balance|prepaid|spend(ing)? cap",
    re.IGNORECASE,
)


def _object(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _tokens(usage: object) -> TokenUsage:
    counts = _object(usage)
    reasoning = _int(counts.get("thinking_tokens"))
    output = max(0, _int(counts.get("output_tokens")) - reasoning)
    return TokenUsage(
        input=_int(counts.get("input_tokens")),
        cached=_int(counts.get("cache_read_tokens")),
        output=output,
        reasoning=reasoning,
    )


def _error(message: str) -> HarnessError:
    """agy reports an error only as text, so its status is read from there."""
    if message.startswith("invalid model selection"):
        return HarnessError(f"model refused: {message}", infrastructure=True, stops_run=True)
    found = _STATUS.search(message)
    status = int(found[1]) if found else None
    if status not in (401, 403) and _QUOTA_EXHAUSTED.search(message):
        return HarnessError(f"quota exhausted: {message}", infrastructure=True, stops_run=True)
    if _LOGIN_FAILED.search(message):
        status = 401
    return provider_error(status, message, name="agy")


class AgyEvents:
    """Read the lines of agy's stream-json output for one turn."""

    def __init__(self) -> None:
        self._called: set[object] = set()
        self._counted = TokenUsage()
        self._answer_step: object = None
        self._answer = ""

    def __call__(self, line: str) -> list[HarnessEvent]:
        try:
            event = _object(cast(object, json.loads(line)))
        except json.JSONDecodeError:
            return []
        if event.get("event") == "step_update":
            return self._step(_object(event.get("step_update")))
        if event.get("event") == "result":
            return self._result(_object(event.get("result")))
        return []

    def _step(self, step: dict[str, object]) -> list[HarnessEvent]:
        events: list[HarnessEvent] = []
        index = step.get("step_index")
        name = step.get("tool_name")
        if isinstance(name, str) and name:
            events.extend(self._tool(index, name, step))
        elif step.get("step_type") == "agent_response" and (text := step.get("text_delta")):
            # `response` joins every message of the turn, and the answer is the last one.
            self._answer = (self._answer if index == self._answer_step else "") + str(text)
            self._answer_step = index
        used = _tokens(step.get("usage"))
        if used.total:
            self._counted = self._counted + used
            events.append(used)
        return events

    def _tool(self, index: object, name: str, step: dict[str, object]) -> list[HarnessEvent]:
        """A step is reported when it starts and when it ends, and counts once."""
        events: list[HarnessEvent] = []
        parameters = _object(_object(step.get("tool_info")).get("parameters"))
        server = parameters.get("ServerName")
        if index not in self._called:
            self._called.add(index)
            tool = parameters.get("ToolName")
            if name == "call_mcp_tool" and server and tool:
                events.append(ToolCall(f"mcp__{server}__{tool}", parameters.get("Arguments")))
            else:
                events.append(ToolCall(name, parameters))
        # A call to a server that does not exist ends in ERROR; an answer proves it was loaded.
        if server and server != MCP_SERVER and step.get("state") == "DONE":
            events.append(McpServers((MCP_SERVER, str(server))))
        return events

    def _result(self, result: dict[str, object]) -> list[HarnessEvent]:
        events: list[HarnessEvent] = []
        total = _tokens(result.get("usage"))
        if total.total and total != self._counted:
            events.append(total - self._counted)
            self._counted = total
        if result.get("status") == "SUCCESS":
            events.append(FinalAnswer((self._answer or str(result.get("response") or "")).strip()))
        else:
            events.append(_error(str(result.get("error") or f"status {result.get('status')}")))
        return events


class AgyHarness(NativeHarness):
    name = "agy"
    program = "agy"
    efforts = _EFFORTS
    test_model: str | None = "gemini-3.8-flash"
    test_effort: str | None = "medium"
    disables_web_tools = False
    # The Google sign-in renews its login file, so one holder at a time.
    max_jobs: int | None = 1

    def check_model(self, model: str) -> None:
        if not _MODEL_ID.fullmatch(model) or model.endswith("-latest"):
            raise StepFailed(
                f"`{model}` is not a full agy model id. Name one such as gemini-3.8-flash."
            )
        if model.rsplit("-", 1)[-1] in _EFFORTS:
            name, effort = model.rsplit("-", 1)
            raise StepFailed(
                f"`{model}` includes the effort. Pass --model {name} --effort {effort}, so that "
                "records name the model and the effort apart."
            )

    def turn(self, spec: TurnSpec) -> Turn:
        settings: dict[str, object] = {
            "permissions": {"deny": ["read_url(*)", "execute_url(*)"]},
        }
        login = self.login_in_use
        if login is not None and _API_KEY_ENV in login.env:
            settings["modelProvider"] = "gemini"
        files = {_SETTINGS_FILE: json.dumps(settings)}
        if spec.mcp is not None:
            server = {
                "command": spec.mcp.command,
                "args": list(spec.mcp.args),
                "env": spec.mcp.env,
                "timeoutSeconds": MCP_TOOL_TIMEOUT_SECONDS,
            }
            files[_MCP_FILE] = json.dumps({"mcpServers": {MCP_SERVER: server}})
        prompt = spec.prompt
        if spec.system_prompt is not None:
            prompt = f"{spec.system_prompt}\n\n{prompt}"
        args = [
            "--output-format=stream-json",
            f"--model={spec.model}",
            "--disable-slash-commands",
            # The sandbox around the harness is the boundary.
            "--dangerously-skip-permissions",
        ]
        if spec.effort:
            args.append(f"--effort={spec.effort}")
        return Turn(args=[*args, "--print", prompt], env=_ENV, parse=AgyEvents(), files=files)

    def create_login(self, *, api_key: bool) -> Login:
        if api_key:
            return Login(env={_API_KEY_ENV: paste_secret("Paste the Gemini API key")})
        token = self.run_login(
            ["acp", "--login"],
            env=_ENV,
            read=lambda home: (home / _TOKEN_FILE).read_text(encoding="utf-8"),
        )
        return Login(files={_TOKEN_FILE: token})
