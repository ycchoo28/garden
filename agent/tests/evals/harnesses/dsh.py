"""The dsh adapter: Garden's own harness, with models routed through the Garden model gateway."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import yaml

from garden.dsh.launcher import entry_point
from garden.dsh.patch import TOKEN_ENV, render_patch
from garden.trace_contract import GARDEN_EVAL_TRACEPARENT_ENV
from tests.evals import runner
from tests.evals.harnesses.base import (
    FinalAnswer,
    HarnessEvent,
    Launch,
    TokenUsage,
    ToolCall,
    TrialSetup,
)
from tests.shared.garden_cli import store_token
from tests.shared.paths import AGENT_ROOT
from tests.shared.transcript import StepFailed

MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:+-]{0,199}$")


def _object(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    return cast(dict[str, object], value)


def eval_gateway(environ: dict[str, str]) -> tuple[str, str, list[str]]:
    """Read the gateway URL, optional bearer key and ordered model allowlist."""
    upstream_url = environ.get("GARDEN_EVAL_UPSTREAM_URL", "").strip().rstrip("/")
    if not upstream_url:
        raise StepFailed("GARDEN_EVAL_UPSTREAM_URL is not set.")
    try:
        parsed = urlsplit(upstream_url)
    except ValueError as error:
        raise StepFailed(
            "GARDEN_EVAL_UPSTREAM_URL must be a valid HTTP or HTTPS base URL."
        ) from error
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise StepFailed("GARDEN_EVAL_UPSTREAM_URL must be an HTTP or HTTPS base URL.")
    models: list[str] = []
    for part in environ.get("GARDEN_EVAL_MODELS", "").split(","):
        model = part.strip()
        if model and model not in models:
            if not MODEL_ID.fullmatch(model):
                raise StepFailed("GARDEN_EVAL_MODELS contains a model id dsh cannot use.")
            models.append(model)
    if not models:
        raise StepFailed("GARDEN_EVAL_MODELS must name at least one model.")
    return upstream_url, environ.get("GARDEN_EVAL_UPSTREAM_KEY", ""), models


def _token_total(value: object) -> int | None:
    usage = _object(value)
    if usage is None:
        return None
    total = usage.get("totalTokens")
    if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
        return total
    input_tokens = usage.get("inputTokens")
    output_tokens = usage.get("outputTokens")
    if (
        isinstance(input_tokens, int)
        and not isinstance(input_tokens, bool)
        and input_tokens >= 0
        and isinstance(output_tokens, int)
        and not isinstance(output_tokens, bool)
        and output_tokens >= 0
    ):
        return input_tokens + output_tokens
    return None


def parse_line(line: str) -> list[HarnessEvent]:
    """Read one line of `dsh --json` output."""
    try:
        event = _object(cast(object, json.loads(line)))
    except json.JSONDecodeError:
        return []
    if event is None:
        return []
    if event.get("type") == "tool_call":
        name = event.get("tool")
        return [ToolCall(name if isinstance(name, str) else "unknown", event.get("input"))]
    if event.get("type") == "status" and event.get("phase") == "step_end":
        tokens = _token_total(event.get("usage"))
        return [] if tokens is None else [TokenUsage(tokens)]
    if event.get("type") == "final":
        answer = event.get("text")
        return [FinalAnswer(answer)] if isinstance(answer, str) else []
    return []


def installed_dsh_entry(environ: dict[str, str]) -> Path | None:
    """Find the installed dsh entry point without reading the trial's sealed home."""
    user_home = Path(environ.get("HOME", str(Path.home())))
    garden_home = Path(environ.get("GARDEN_HOME", str(user_home / ".garden")))
    dsh_home = Path(environ.get("GARDEN_DSH_HOME", str(user_home / ".dsh")))
    for candidate in (entry_point(dsh_home), entry_point(garden_home)):
        if candidate.is_file():
            return candidate
    return None


class DshHarness:
    name = "dsh"

    def __init__(
        self,
        *,
        gateway_url: str = "",
        upstream_key: str = "",
        configured_models: tuple[str, ...] = (),
        environ: dict[str, str] | None = None,
    ) -> None:
        self.gateway_url = gateway_url
        self.upstream_key = upstream_key
        self.configured_models = configured_models
        self.environ = {} if environ is None else environ

    @classmethod
    def from_environment(cls, environ: dict[str, str]) -> DshHarness:
        gateway_url, upstream_key, models = eval_gateway(environ)
        return cls(
            gateway_url=gateway_url,
            upstream_key=upstream_key,
            configured_models=tuple(models),
            environ=environ,
        )

    @property
    def secrets(self) -> tuple[str, ...]:
        return (self.upstream_key,) if self.upstream_key else ()

    def models(self, selected: str | None) -> list[str]:
        if selected is None:
            return list(self.configured_models)
        if selected not in self.configured_models:
            raise StepFailed("The selected model is not listed in GARDEN_EVAL_MODELS.")
        return [selected]

    def prerequisites_missing(self, environ: dict[str, str]) -> list[str]:
        missing: list[str] = []
        if shutil.which("node", path=environ.get("PATH")) is None:
            missing.append("Node.js is not installed; dsh requires Node.js on PATH")
        if installed_dsh_entry(environ) is None:
            missing.append(
                "dsh is not installed; install Garden's dsh bundle before running model evals"
            )
        return missing

    def version(self) -> str:
        entry = installed_dsh_entry(self.environ)
        if entry is None:
            return "unknown"
        try:
            package = _object(
                cast(object, json.loads((entry.parents[1] / "package.json").read_text("utf-8")))
            )
        except (OSError, json.JSONDecodeError):
            return "unknown"
        version = package.get("version") if package is not None else None
        return version if isinstance(version, str) else "unknown"

    def trial_api_env(self, *, model: str, token_budget: int) -> dict[str, str]:
        """Point the trial API's model gateway at the eval upstream."""
        return {
            "GARDEN_AGENT_MODEL_UPSTREAM_URL": self.gateway_url,
            "GARDEN_AGENT_MODEL_API_KEY": self.upstream_key,
            "GARDEN_AGENT_MODEL_MODELS": model,
            "GARDEN_AGENT_MODEL_DEFAULT": model,
            "GARDEN_AGENT_MODEL_TOKENS_PER_DAY": str(token_budget + 1),
        }

    def prepare(self, setup: TrialSetup) -> Launch:
        """Build dsh's sealed home, Garden MCP overlay and gateway credentials for one trial."""
        entry = installed_dsh_entry(setup.environ)
        if entry is None:
            raise StepFailed(
                "dsh is not installed. Install Garden's dsh bundle before running model evals."
            )
        node = shutil.which("node", path=setup.environ.get("PATH"))
        if node is None:
            raise StepFailed("Node.js is not installed. dsh requires Node.js on PATH.")

        home = setup.home
        portal_url = setup.portal_url
        traceparent = setup.traceparent
        home.mkdir(parents=True, exist_ok=True)
        setup.workspace.mkdir(parents=True, exist_ok=True)
        dsh_home = home / ".dsh"
        dsh_home.mkdir(parents=True, exist_ok=True)
        secret_file = home / "secrets.json"
        garden_launcher = home / ".local" / "bin" / "garden"
        garden_launcher.parent.mkdir(parents=True, exist_ok=True)
        garden_launcher.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m garden "$@"\n',
            encoding="utf-8",
        )
        garden_launcher.chmod(0o700)

        child_env = {
            name: value for name, value in setup.environ.items() if not name.startswith("GARDEN_")
        }
        child_env.update(
            {
                "HOME": str(home),
                "DSH_HOME": str(dsh_home),
                "GARDEN_AGENT_MODEL_TOKEN": setup.acting_token,
                "GARDEN_API_URL": portal_url,
                "GARDEN_HOME": str(home / ".garden"),
                "GARDEN_SECRET_STORE": f"file:{secret_file}",
                "PYTHONPATH": str(AGENT_ROOT / "src"),
            }
        )
        store_token(child_env, portal_url, setup.acting_token, device=f"eval-{setup.task.id}")
        child_env[TOKEN_ENV] = setup.acting_token

        template = AGENT_ROOT / "install" / "dsh" / "cordis.patch.yml"
        patch_value = cast(
            object,
            yaml.safe_load(
                render_patch(
                    template.read_text(encoding="utf-8"),
                    garden_command=str(garden_launcher),
                    base_url=f"{portal_url.rstrip('/')}/api/agent/model/v1",
                    model=setup.model,
                )
            ),
        )
        if not isinstance(patch_value, list):
            raise StepFailed("dsh's configuration template is invalid.")
        patch = cast(list[object], patch_value)
        # Eval trials already have stable task IDs. Use DSH's deterministic fallback
        # title instead of paying for an auxiliary completion that obscures the task thread.
        patch.append({"id": "session-title-llm", "disabled": True})
        for layer_value in patch:
            layer = _object(layer_value)
            rows_value = layer.get("insert") if layer is not None else None
            if not isinstance(rows_value, list):
                continue
            for row_value in cast(list[object], rows_value):
                row = _object(row_value)
                if row is not None and row.get("id") == "mcp-garden":
                    config = _object(row.get("config"))
                    if config is not None:
                        mcp_env = {
                            "GARDEN_API_URL": portal_url,
                            "GARDEN_SECRET_STORE": f"file:{secret_file}",
                            "GARDEN_HOME": str(home / ".garden"),
                            "PYTHONPATH": str(AGENT_ROOT / "src"),
                        }
                        if traceparent:
                            mcp_env[GARDEN_EVAL_TRACEPARENT_ENV] = traceparent
                        config["env"] = mcp_env
                if row is not None and row.get("id") == "llm-pi-ai" and traceparent:
                    config = _object(row.get("config"))
                    providers = _object(config.get("providers")) if config is not None else None
                    provider = (
                        _object(providers.get("garden-portal")) if providers is not None else None
                    )
                    if provider is not None:
                        provider["headers"] = {"traceparent": traceparent}
        (dsh_home / "cordis.patch.yml").write_text(
            yaml.safe_dump(patch, sort_keys=False), encoding="utf-8"
        )
        return Launch(
            command=[node, str(entry), "--profile", "headless", "--json", setup.task.prompt],
            env=child_env,
            parse=parse_line,
            secrets=self.secrets,
        )

    def gateway_tokens(self, api_url: str, acting_token: str) -> int | None:
        return runner.gateway_usage_total(api_url, acting_token)
