"""The dsh adapter: Garden's own harness, with models routed through the Garden model gateway."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from typing import cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import yaml

from evals.harnesses.base import (
    QUOTA_REASON,
    FinalAnswer,
    HarnessError,
    HarnessEvent,
    Launch,
    TokenUsage,
    ToolCall,
    TrialSetup,
)
from evals.harnesses.environment import base_environment
from evals.harnesses.isolation import check_no_guidance
from evals.running import runner
from garden.dsh.launcher import entry_point
from garden.dsh.patch import TOKEN_ENV, render_patch
from garden.trace_contract import GARDEN_EVAL_TRACEPARENT_ENV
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


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _token_usage(value: object) -> TokenUsage | None:
    usage = _object(value)
    if usage is None:
        return None
    total = _non_negative_int(usage.get("totalTokens"))
    # dsh writes zeros when a request reported nothing, and every real request uses tokens.
    if total == 0:
        return None
    input_tokens = _non_negative_int(usage.get("inputTokens"))
    output_tokens = _non_negative_int(usage.get("outputTokens"))
    cached_tokens = (
        _non_negative_int(usage.get("cachedInputTokens"))
        or _non_negative_int(usage.get("cacheReadInputTokens"))
        or _non_negative_int(usage.get("cachedTokens"))
        or 0
    )
    reasoning_tokens = (
        _non_negative_int(usage.get("reasoningTokens"))
        or _non_negative_int(usage.get("reasoningOutputTokens"))
        or 0
    )
    if input_tokens is not None and output_tokens is not None:
        parsed = TokenUsage(
            input=input_tokens,
            cached=cached_tokens,
            output=output_tokens,
            reasoning=reasoning_tokens,
        )
        if parsed.total > 0:
            return parsed
    if total is not None and total > 0:
        return TokenUsage(input=total)
    return None


# dsh's codes for a failed model request (dsh-llm and dsh-llm-pi-ai). Any other code, such as
# CONTEXT_WINDOW_EXCEEDED, can come from what the agent did.
_LOGIN_CODES = frozenset({"AUTH", "MISSING_CREDENTIAL", "INVALID_CREDENTIAL"})
_QUOTA_CODES = frozenset({"QUOTA", "ACCOUNT_QUOTA"})
_PROVIDER_CODES = frozenset({"RATE_LIMIT", "SERVER", "STREAM_CLOSED", "TIMEOUT", "TRANSPORT"})
_INFRASTRUCTURE_CODES = _PROVIDER_CODES | {"INVALID_CONFIG", "NO_ADAPTER", "UNKNOWN_MODEL"}


def request_error(code: str, message: str) -> HarnessError:
    """Classify the failed model request that ended a dsh turn."""
    detail = f"{code}: {message}"
    if code in _LOGIN_CODES:
        return HarnessError(f"login failed: {detail}", infrastructure=True, stops_run=True)
    if code in _QUOTA_CODES:
        return HarnessError(f"quota exhausted: {detail}", infrastructure=True, stops_run=True)
    return HarnessError(detail, infrastructure=code in _INFRASTRUCTURE_CODES)


class DshEvents:
    """Read the lines of `dsh --json` output for one trial.

    A failed model request ends its turn with an error reason, and dsh still writes a `final` event.
    A later turn can succeed, so the error counts only once the run is final.
    """

    def __init__(self) -> None:
        self._turn_error: dict[str, object] | None = None

    def __call__(self, line: str) -> list[HarnessEvent]:
        try:
            event = _object(cast(object, json.loads(line)))
        except json.JSONDecodeError:
            return []
        if event is None:
            return []
        kind = event.get("type")
        if kind == "tool_call":
            name = event.get("tool")
            return [ToolCall(name if isinstance(name, str) else "unknown", event.get("input"))]
        if kind == "status" and event.get("phase") == "step_end":
            tokens = _token_usage(event.get("usage"))
            return [] if tokens is None else [tokens]
        if kind == "status" and event.get("phase") == "turn_end":
            reason = _object(event.get("reason")) or {}
            failed = reason.get("kind") == "error"
            self._turn_error = (_object(reason.get("error")) or {}) if failed else None
            return []
        if kind == "final":
            events: list[HarnessEvent] = []
            if self._turn_error is not None:
                events.append(
                    request_error(
                        str(self._turn_error.get("code") or "UNKNOWN"),
                        str(self._turn_error.get("message") or "no message"),
                    )
                )
            answer = event.get("text")
            if isinstance(answer, str):
                events.append(FinalAnswer(answer))
            return events
        if kind == "error":
            return [HarnessError(str(event.get("message") or "dsh failed"), infrastructure=True)]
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
    disables_web_tools = True
    effort: str | None = None
    default_jobs = 2
    max_jobs: int | None = None
    trial_parent: Path | None = None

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
    def from_environment(cls, environ: dict[str, str], effort: str | None = None) -> DshHarness:
        if effort is not None:
            raise StepFailed("dsh takes no --effort: its models are routed through the gateway.")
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

    def models(self, selected: list[str] | None) -> list[str]:
        if not selected:
            return list(self.configured_models)
        if any(model not in self.configured_models for model in selected):
            raise StepFailed("The selected model is not listed in GARDEN_EVAL_MODELS.")
        return list(dict.fromkeys(selected))

    def check(self, models: list[str]) -> None:
        """The gateway's upstream needs no check of its own: the first trial tells."""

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

        child_env = base_environment(setup.environ)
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
                    base_url=f"{setup.gateway_url.rstrip('/')}/api/agent/model/v1",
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
        if setup.task.web_tools_off:
            # The row of dsh's base patch that gives the model web_fetch and web_search.
            patch.append({"id": "tool-web", "disabled": True})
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
        check_no_guidance(setup.workspace, home)
        return Launch(
            command=[node, str(entry), "--profile", "headless", "--json", setup.task.prompt],
            env=child_env,
            parse=self.launch_parser(),
            secrets=self.secrets,
        )

    def launch_parser(self) -> DshEvents:
        return DshEvents()

    def explain(self, error: HarnessError, model: str) -> HarnessError:
        """Ask the upstream why it refused.

        The model gateway answers 502 for every upstream refusal and keeps no reason, so a bad key
        or an empty quota looks like an outage from inside the trial. One tiny request to the
        upstream tells them apart.
        """
        if not error.infrastructure or error.stops_run or not self.gateway_url:
            return error
        if error.message.partition(":")[0] not in _PROVIDER_CODES:
            return error
        headers = {"Content-Type": "application/json"}
        if self.upstream_key:
            headers["Authorization"] = f"Bearer {self.upstream_key}"
        body = {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "OK?"}]}
        request = Request(
            f"{self.gateway_url}/chat/completions",
            data=json.dumps(body).encode(),
            headers=headers,
        )
        try:
            with urlopen(request, timeout=30):
                return error
        except HTTPError as refusal:
            status = refusal.code
            reason = refusal.read(2000).decode("utf-8", errors="replace")
        except (URLError, TimeoutError, OSError):
            return error
        if status in (401, 403):
            return HarnessError(
                f"login failed: the eval upstream refused GARDEN_EVAL_UPSTREAM_KEY (HTTP {status})",
                infrastructure=True,
                stops_run=True,
            )
        if status == 402 or QUOTA_REASON.search(reason):
            return HarnessError(
                f"quota exhausted: the eval upstream answered HTTP {status}",
                infrastructure=True,
                stops_run=True,
            )
        return replace(error, message=f"{error.message} (the eval upstream answered HTTP {status})")

    def gateway_tokens(self, api_url: str, acting_token: str) -> int | None:
        return runner.gateway_usage_total(api_url, acting_token)
