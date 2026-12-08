"""The Claude Code adapter.

`claude --print --output-format=stream-json` with a trial `CLAUDE_CONFIG_DIR`, only the MCP
servers of its generated file, no settings sources, skills or saved session, and its web tools
off. It never uses `--bare`, which reads only API keys.

Tokens are input, cache writes, cache reads and output; reasoning is already inside output. Each
model message reports its usage as it arrives, so the token budget acts during the turn, and the
closing `result` event corrects the total.
"""

from __future__ import annotations

import getpass
import json
import re
import subprocess
import sys
import tempfile
from typing import cast

from tests.evals.harnesses.base import (
    Cost,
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
    provider_error,
)
from tests.shared.transcript import StepFailed

# A full id names a version, such as claude-haiku-5-5; `sonnet` and `-latest` move.
_MODEL_ID = re.compile(r"^claude-(?:[a-z]+-)*\d[\w.-]*$")
_TOKEN_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_RESULT_KEYS = ("inputTokens", "cacheCreationInputTokens", "cacheReadInputTokens", "outputTokens")


def _object(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _count(usage: dict[str, object], keys: tuple[str, ...]) -> int:
    return sum(value for key in keys if isinstance(value := usage.get(key), int))


class ClaudeEvents:
    """Read the lines of Claude Code's stream-json output for one turn."""

    def __init__(self) -> None:
        # Tokens already reported, by model message, since each content block repeats them.
        self._messages: dict[str, int] = {}

    def __call__(self, line: str) -> list[HarnessEvent]:
        try:
            event = _object(cast(object, json.loads(line)))
        except json.JSONDecodeError:
            return []
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            return self._servers(event)
        if kind == "assistant":
            return self._message(_object(event.get("message")))
        if kind == "rate_limit_event":
            info = _object(event.get("rate_limit_info"))
            if info.get("status") == "rejected":
                limit = info.get("rateLimitType") or "usage"
                return [
                    HarnessError(
                        f"quota exhausted: the {limit} limit is reached",
                        infrastructure=True,
                        stops_run=True,
                    )
                ]
        if kind == "result":
            return self._result(event)
        return []

    def _servers(self, event: dict[str, object]) -> list[HarnessEvent]:
        listed = event.get("mcp_servers")
        servers = [_object(item) for item in cast(list[object], listed or [])]
        events: list[HarnessEvent] = [McpServers(tuple(str(item.get("name")) for item in servers))]
        events.extend(
            HarnessError(f"the {item.get('name')} MCP server failed to start", infrastructure=True)
            for item in servers
            if item.get("status") == "failed"
        )
        return events

    def _message(self, message: dict[str, object]) -> list[HarnessEvent]:
        events: list[HarnessEvent] = []
        content = message.get("content")
        for block_value in cast(list[object], content) if isinstance(content, list) else []:
            block = _object(block_value)
            if block.get("type") == "tool_use":
                events.append(ToolCall(str(block.get("name")), block.get("input")))
        total = _count(_object(message.get("usage")), (*_TOKEN_KEYS, "output_tokens"))
        identity = str(message.get("id"))
        if total > self._messages.get(identity, 0):
            events.append(TokenUsage(total - self._messages.get(identity, 0)))
            self._messages[identity] = total
        return events

    def _result(self, event: dict[str, object]) -> list[HarnessEvent]:
        events: list[HarnessEvent] = []
        by_model = _object(event.get("modelUsage"))
        total = sum(_count(_object(usage), _RESULT_KEYS) for usage in by_model.values())
        reported = sum(self._messages.values())
        if total and total != reported:
            events.append(TokenUsage(total - reported))
        cost = event.get("total_cost_usd")
        if isinstance(cost, (int, float)) and total:
            events.append(Cost(float(cost)))
        text = str(event.get("result") or "")
        if event.get("is_error") is True or event.get("subtype") != "success":
            status = event.get("api_error_status")
            if isinstance(status, int) or event.get("terminal_reason") == "api_error":
                events.append(
                    provider_error(
                        status if isinstance(status, int) else None,
                        text or "the model request failed",
                        name="claude",
                    )
                )
            else:
                events.append(
                    HarnessError(
                        f"claude ended with {event.get('subtype')}: {text}", infrastructure=False
                    )
                )
        else:
            events.append(FinalAnswer(text))
        return events


class ClaudeHarness(NativeHarness):
    name = "claude"
    program = "claude"
    test_model: str | None = "claude-haiku-5-5"
    efforts = ("low", "medium", "high", "xhigh", "max")

    def check_model(self, model: str) -> None:
        if not _MODEL_ID.fullmatch(model) or model.endswith("-latest"):
            raise StepFailed(
                f"`{model}` is not a full Claude model id. Name the version, such as "
                "claude-haiku-5-5, so that records stay comparable."
            )

    def turn(self, spec: TurnSpec) -> Turn:
        args = [
            "--print",
            "--output-format=stream-json",
            "--verbose",
            f"--model={spec.model}",
            "--setting-sources=",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--strict-mcp-config",
            # The sandbox around the harness is the boundary.
            "--dangerously-skip-permissions",
            "--disallowedTools=WebFetch,WebSearch",
        ]
        if spec.effort:
            args.append(f"--effort={spec.effort}")
        files: dict[str, str] = {}
        if spec.mcp is not None:
            server = {
                "type": "stdio",
                "command": spec.mcp.command,
                "args": list(spec.mcp.args),
                "env": spec.mcp.env,
            }
            files["mcp.json"] = json.dumps({"mcpServers": {MCP_SERVER: server}})
            args.append(f"--mcp-config={spec.home / 'mcp.json'}")
        if spec.system_prompt is not None:
            args += ["--tools=", f"--system-prompt={spec.system_prompt}"]
        return Turn(
            args=[*args, "--", spec.prompt],
            env={
                "CLAUDE_CONFIG_DIR": str(spec.home / "claude"),
                "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "CLAUDE_CODE_MAX_RETRIES": "5",
                "DISABLE_AUTOUPDATER": "1",
                "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
                # Offer Garden's tools directly, not behind Claude Code's own tool search.
                "ENABLE_TOOL_SEARCH": "false",
                "MCP_TIMEOUT": "60000",
                "MCP_TOOL_TIMEOUT": str(MCP_TOOL_TIMEOUT_SECONDS * 1000),
            },
            parse=ClaudeEvents(),
            files=files,
        )

    def create_login(self, *, api_key: bool) -> Login:
        if api_key:
            return Login(env={"ANTHROPIC_API_KEY": _paste("Paste the Anthropic API key")})
        program = self._program()
        if program is None:
            raise StepFailed("claude is not installed.")
        with tempfile.TemporaryDirectory(prefix="garden-eval-login-") as home:
            subprocess.run(
                [str(program), "setup-token"],
                env={
                    **base_environment(self.environ),
                    "HOME": home,
                    "CLAUDE_CONFIG_DIR": f"{home}/claude",
                },
                check=False,
            )
        token = _paste("Paste the token that `claude setup-token` printed")
        if not token.startswith("sk-ant-oat"):
            raise StepFailed("That is not a setup token: it should start with sk-ant-oat.")
        return Login(env={"CLAUDE_CODE_OAUTH_TOKEN": token})


def _paste(prompt: str) -> str:
    """Read a credential without showing it. A terminal may have wrapped it with spaces."""
    entered = getpass.getpass(f"{prompt}: ") if sys.stdin.isatty() else sys.stdin.readline()
    value = "".join(entered.split())
    if not value:
        raise StepFailed("Nothing was entered.")
    return value
