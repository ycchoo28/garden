"""What every native harness shares: its own login and model, Garden over MCP, and the sandbox.

A native harness calls its provider itself. Only its Garden tool calls reach the trial:
harness -> `garden mcp` (stdio) -> trial API. An adapter adds the harness's command line, its
generated config and its event parser.
"""

from __future__ import annotations

import getpass
import re
import shutil
import subprocess
import sys
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from garden.trace_contract import (
    GARDEN_EVAL_RUN_ID_ENV,
    GARDEN_EVAL_TRACEPARENT_ENV,
    GARDEN_EVAL_TRIAL_ID_ENV,
    GEN_AI_CAPTURE_CONTENT_ENV,
)
from tests.evals.harnesses.base import (
    QUOTA_REASON,
    HarnessError,
    HarnessEvent,
    Launch,
    TrialSetup,
)
from tests.evals.harnesses.environment import base_environment
from tests.evals.harnesses.isolation import check_home, check_no_guidance
from tests.evals.harnesses.logins import Login, LoginStore, refreshed_files, write_private
from tests.evals.harnesses.otlp_relay import start_relay
from tests.evals.harnesses.process import HarnessRun, run_harness
from tests.evals.harnesses.sandbox import (
    program_paths,
    python_paths,
    sandbox_command,
    sandbox_problem,
)
from tests.evals.telemetry import trace_export
from tests.shared.garden_cli import store_token
from tests.shared.paths import AGENT_ROOT
from tests.shared.transcript import StepFailed

# The portal gives a person ten minutes to answer a confirmation, and the Garden tool call waits.
MCP_TOOL_TIMEOUT_SECONDS = 660
MCP_SERVER = "garden"

# `garden`, with its spans exported and joined to the trial's trace.
_GARDEN_LAUNCHER = f"""import os
import sys

endpoint = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
if endpoint:
    from opentelemetry import context, propagate, trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    provider = TracerProvider(resource=Resource.create({{"service.name": "garden-mcp"}}))
    provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter(endpoint, timeout=5)))
    trace.set_tracer_provider(provider)
    parent = os.environ.get("{GARDEN_EVAL_TRACEPARENT_ENV}", "")
    context.attach(propagate.extract({{"traceparent": parent}}))

from garden.cli import main

sys.exit(main())
"""


@dataclass(frozen=True)
class McpServerSpec:
    command: str
    args: tuple[str, ...]
    env: dict[str, str]


@dataclass(frozen=True)
class TurnSpec:
    """One headless turn: a trial with Garden's MCP server, or a plain question with no tools."""

    model: str
    effort: str | None
    prompt: str
    home: Path
    mcp: McpServerSpec | None = None
    # Replaces the harness's system prompt, for a plain question.
    system_prompt: str | None = None


@dataclass(frozen=True)
class Turn:
    """An adapter's side of one turn."""

    args: list[str]
    env: dict[str, str]
    parse: Callable[[str], list[HarnessEvent]]
    # Generated config, by its path inside the home.
    files: dict[str, str] = field(default_factory=dict[str, str])
    # A script that starts the command itself, inside the sandbox.
    wrapper: tuple[Path, ...] = ()


def provider_error(status: int | None, message: str, *, name: str) -> HarnessError:
    """Classify a failed model request by its HTTP status and what the provider said."""
    detail = f"HTTP {status}: {message}" if status else message
    hint = f"Run `just agent-eval-login {name}`."
    if status in (401, 403):
        return HarnessError(f"login failed: {detail} {hint}", infrastructure=True, stops_run=True)
    if status == 402 or QUOTA_REASON.search(message):
        return HarnessError(f"quota exhausted: {detail}", infrastructure=True, stops_run=True)
    if status == 404:
        return HarnessError(f"model refused: {detail}", infrastructure=True, stops_run=True)
    # A request the agent's own work made too large or malformed.
    return HarnessError(detail, infrastructure=status not in (400, 413, 422))


def paste_secret(prompt: str) -> str:
    """Read a credential without showing it. A terminal may have wrapped it with spaces."""
    entered = getpass.getpass(f"{prompt}: ") if sys.stdin.isatty() else sys.stdin.readline()
    value = "".join(entered.split())
    if not value:
        raise StepFailed("Nothing was entered.")
    return value


class NativeHarness(ABC):
    name: str
    # The installed command.
    program: str
    efforts: tuple[str, ...] = ()
    # The model and effort `agent-eval-login` tests a new login with, unless told another.
    test_model: str | None = None
    test_effort: str | None = None
    # Built-in web tools are always off in a native trial.
    disables_web_tools = True
    default_jobs = 1
    # Set where the harness rotates its credential file.
    max_jobs: int | None = None
    # Not the system temp folder, which some CLIs refuse to work in.
    trial_parent: Path | None = Path("/var/tmp")

    def __init__(self, *, environ: dict[str, str], effort: str | None = None) -> None:
        if effort is not None:
            self.check_effort(effort)
        self.environ = environ
        self.effort = effort
        self.logins = LoginStore.from_environment(environ)
        self._relay: str | None = None
        # The login of the turn being built, for an adapter whose config depends on its kind.
        self.login_in_use: Login | None = None

    @abstractmethod
    def check_model(self, model: str) -> None:
        """Refuse an alias or a name that is not a full model id."""

    def check_effort(self, effort: str) -> None:
        if effort not in self.efforts:
            choices = ", ".join(self.efforts) or "none"
            raise StepFailed(f"{self.name} takes no effort `{effort}` (choices: {choices}).")

    @abstractmethod
    def turn(self, spec: TurnSpec) -> Turn: ...

    @abstractmethod
    def create_login(self, *, api_key: bool) -> Login:
        """Run the harness's own login flow, apart from the everyday one."""

    def refreshed_login(self, home: Path, login: Login) -> Login:
        """The login as the harness left it in a home, with any token it refreshed."""
        return refreshed_files(home, login)

    def run_login(
        self,
        args: list[str],
        *,
        env: dict[str, str],
        read: Callable[[Path], str] = lambda _: "",
    ) -> str:
        """Run the CLI's own sign-in on the developer's terminal, in the sandbox.

        The home is new and empty, and neither the everyday login nor a keyring can be reached.
        Returns what `read` finds in that home before it is removed.
        """
        program = self._program()
        if program is None:
            raise StepFailed(f"{self.program} is not installed.")
        command, readable = program_paths(program, self.environ)
        with tempfile.TemporaryDirectory(
            prefix="garden-eval-login-", dir=self.trial_parent
        ) as folder:
            home = Path(folder)
            for name, value in env.items():
                if value.startswith("~/"):
                    env = {**env, name: str(home / value[2:])}
                    Path(env[name]).mkdir(parents=True, exist_ok=True)
            subprocess.run(
                sandbox_command([*command, *args], writable=[home], readable=readable, cwd=home),
                env={
                    **base_environment(self.environ),
                    **env,
                    "HOME": folder,
                    "PATH": "/usr/local/bin:/usr/bin:/bin",
                },
                check=False,
            )
            try:
                return read(home)
            except OSError as error:
                raise StepFailed(
                    f"{self.program} stored no login file, so nothing was saved."
                ) from error

    @property
    def secrets(self) -> tuple[str, ...]:
        login = self.logins.load(self.name)
        return () if login is None else login.secrets

    def models(self, selected: list[str] | None) -> list[str]:
        if not selected:
            raise StepFailed(
                f"{self.name} needs --model with a full model id, so that its changing default "
                "is never tested by accident."
            )
        models = list(dict.fromkeys(selected))
        for model in models:
            self.check_model(model)
        return models

    def _program(self) -> Path | None:
        found = shutil.which(self.program, path=self.environ.get("PATH"))
        return None if found is None else Path(found)

    def prerequisites_missing(self, environ: dict[str, str]) -> list[str]:
        missing: list[str] = []
        if self._program() is None:
            missing.append(f"{self.program} is not installed; install it and put it on PATH")
        problem = sandbox_problem(environ)
        if problem is not None:
            missing.append(problem)
        if self.logins.load(self.name) is None:
            missing.append(f"no eval login: run `just agent-eval-login {self.name}`")
        return missing

    def version(self) -> str:
        program = self._program()
        if program is None:
            return "unknown"
        with tempfile.TemporaryDirectory(prefix="garden-eval-version-") as home:
            try:
                printed = subprocess.run(
                    [str(program), "--version"],
                    env={**base_environment(self.environ), "HOME": home},
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                ).stdout
            except (OSError, subprocess.TimeoutExpired):
                return "unknown"
        found = re.search(r"\d+\.\d+\.\d+[\w.-]*", printed)
        return found.group(0) if found else "unknown"

    def trial_api_env(self, *, model: str, token_budget: int) -> dict[str, str]:
        return {}

    def gateway_tokens(self, api_url: str, acting_token: str) -> int | None:
        return None

    def explain(self, error: HarnessError, model: str) -> HarnessError:
        return error

    def check(self, models: list[str]) -> None:
        """Prove the login and each model with one short question, before the first trial."""
        for model in models:
            run, _ = self.ask(model=model, prompt="Reply with the word OK.")
            problem = failed_turn(run)
            if problem is not None:
                hint = f"If the login is the problem, run `just agent-eval-login {self.name}`."
                if "agent-eval-login" in problem.message:
                    hint = ""
                said = f"{self.name} could not use the model {model}: {problem.message}"
                raise StepFailed(f"{said}\n{hint}".strip())

    def ask(
        self,
        *,
        model: str,
        prompt: str,
        system_prompt: str = "You answer in as few words as possible.",
        effort: str | None = None,
        login: Login | None = None,
        timeout: float = 180,
    ) -> tuple[HarnessRun, Login]:
        """One question with no tools and no trial. Also returns the login as it is afterwards."""
        with tempfile.TemporaryDirectory(
            prefix="garden-eval-ask-", dir=self.trial_parent
        ) as folder:
            home, workspace = Path(folder) / "home", Path(folder) / "workspace"
            home.mkdir()
            workspace.mkdir()
            spec = TurnSpec(
                model=model,
                effort=effort or self.effort,
                prompt=prompt,
                home=home,
                system_prompt=system_prompt,
            )
            lease = self.logins.lend(self.name, home, login, refresh=self.refreshed_login)
            try:
                launch = self._launch(spec, workspace, lease.login, close=lease.close)
                run = run_harness(
                    launch,
                    cwd=workspace,
                    budget_tool_calls=1,
                    budget_seconds=timeout,
                    budget_tokens=sys.maxsize,
                )
            finally:
                lease.close()
            return run, lease.login

    def prepare(self, setup: TrialSetup) -> Launch:
        """Generate the trial's config, with Garden's MCP server and nothing else."""
        home, workspace = setup.home, setup.workspace
        home.mkdir(parents=True, exist_ok=True)
        workspace.mkdir(parents=True, exist_ok=True)
        launcher = home / "bin" / "garden_mcp.py"  # `garden.py` would shadow the package
        write_private(launcher, _GARDEN_LAUNCHER)
        mcp_env = {
            "GARDEN_API_URL": setup.portal_url,
            "GARDEN_SECRET_STORE": f"file:{home / 'secrets.json'}",
            "GARDEN_HOME": str(home / ".garden"),
            "PYTHONPATH": str(AGENT_ROOT / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        store_token(mcp_env, setup.portal_url, setup.acting_token, device=f"eval-{setup.task.id}")
        mcp_env.update(self._trace_env(setup))
        spec = TurnSpec(
            model=setup.model,
            effort=self.effort,
            prompt=setup.task.prompt,
            home=home,
            mcp=McpServerSpec(sys.executable, (str(launcher), "mcp"), mcp_env),
        )
        lease = self.logins.lend(self.name, home, refresh=self.refreshed_login)
        try:
            return self._launch(
                spec,
                workspace,
                lease.login,
                close=lease.close,
                written={"bin/garden_mcp.py", "secrets.json"},
                secrets=(setup.acting_token,),
            )
        except BaseException:
            lease.close()
            raise

    def _trace_env(self, setup: TrialSetup) -> dict[str, str]:
        env = {
            name: value
            for name, value in (
                (GARDEN_EVAL_TRACEPARENT_ENV, setup.traceparent),
                (GARDEN_EVAL_RUN_ID_ENV, setup.run_id),
                (GARDEN_EVAL_TRIAL_ID_ENV, setup.trial_id),
            )
            if value
        }
        export = trace_export(setup.environ)
        if export is not None:
            if self._relay is None:
                self._relay = start_relay(*export)
            env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = self._relay
            env[GEN_AI_CAPTURE_CONTENT_ENV] = "SPAN_ONLY"
        return env

    def _launch(
        self,
        spec: TurnSpec,
        workspace: Path,
        login: Login,
        *,
        close: Callable[[], None],
        written: set[str] | None = None,
        secrets: tuple[str, ...] = (),
    ) -> Launch:
        program = self._program()
        if program is None:
            raise StepFailed(f"{self.program} is not installed.")
        self.login_in_use = login
        turn = self.turn(spec)
        for relative, content in turn.files.items():
            write_private(spec.home / relative, content)
        check_home(spec.home, (written or set()) | set(turn.files) | set(login.files))
        generated = {spec.home / relative for relative in turn.files}
        check_no_guidance(workspace, spec.home, up_to=spec.home.parent, generated=generated)
        command, readable = program_paths(program, self.environ)
        if turn.wrapper:
            command = [sys.executable, "-I", *map(str, turn.wrapper), *command]
        env = {
            **base_environment(self.environ),
            **turn.env,
            **login.env,
            "HOME": str(spec.home),
            "PATH": "/usr/local/bin:/usr/bin:/bin",
        }
        return Launch(
            command=sandbox_command(
                [*command, *turn.args],
                writable=[spec.home, workspace],
                readable=[*readable, *python_paths(), *turn.wrapper],
                cwd=workspace,
            ),
            env=env,
            parse=turn.parse,
            secrets=(*login.secrets, *secrets),
            mcp_servers=frozenset({MCP_SERVER} if spec.mcp else ()),
            close=close,
        )


def failed_turn(run: HarnessRun) -> HarnessError | None:
    """Why a plain question got no answer, or None if it did."""
    if run.errors:
        return run.errors[0]
    if run.answered and run.exit_code == 0:
        return None
    said = run.stderr.strip()[-500:]
    reason = "timed out" if run.budget_exceeded == "time" else f"exit code {run.exit_code}"
    return HarnessError(f"no answer ({reason}). {said}".strip(), infrastructure=True)
