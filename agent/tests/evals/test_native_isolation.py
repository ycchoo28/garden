"""What a native trial can see: the sandbox, the environment, the login and the isolation check."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from tests.evals.harnesses.base import TrialSetup
from tests.evals.harnesses.claude import ClaudeHarness
from tests.evals.harnesses.environment import base_environment
from tests.evals.harnesses.isolation import check_home, check_no_guidance
from tests.evals.harnesses.logins import LOGIN_DIR_ENV, Login, LoginStore
from tests.evals.harnesses.process import run_harness
from tests.evals.harnesses.sandbox import sandbox_problem
from tests.evals.tasks import DRAFT_ONE_RECEIPT
from tests.shared.paths import AGENT_ROOT, REPO
from tests.shared.transcript import StepFailed

# A stand-in `claude` that reports what it can reach, then answers like the real one.
_PROBE = """#!/usr/bin/python3
import json, os, sys
def readable(path):
    try:
        os.listdir(path) if os.path.isdir(path) else open(path).read()
        return True
    except OSError:
        return False
seen = {name: readable(path) for name, path in json.loads(PATHS).items()}
seen["env"] = sorted(os.environ)
seen["home_is_trial"] = os.environ["HOME"].endswith("/home")
open(os.path.join(os.getcwd(), "written"), "w").write("ok")
print(json.dumps({"type": "system", "subtype": "init", "mcp_servers": [{"name": "garden"}]}))
print(json.dumps({"type": "result", "subtype": "success", "result": json.dumps(seen)}))
"""


@pytest.mark.skipif(sys.platform != "linux", reason="native harnesses run on Linux only")
def test_a_planted_home_the_repository_and_secrets_stay_out_of_the_sandbox(tmp_path: Path) -> None:
    problem = sandbox_problem(dict(os.environ))
    if problem and not os.environ.get("CI"):
        pytest.skip(problem)
    assert problem is None, problem
    person = tmp_path / "person"
    planted = {
        "instructions": person / ".claude" / "CLAUDE.md",
        "credentials": person / ".claude" / ".credentials.json",
        "garden_login": person / ".garden" / "credentials.json",
        "eval_login": person / "logins" / "claude.json",
    }
    for path in planted.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    LoginStore(person / "logins").save("claude", Login(env={"CLAUDE_CODE_OAUTH_TOKEN": "x" * 30}))
    paths = {name: str(path) for name, path in planted.items()}
    paths |= {"graders": str(AGENT_ROOT / "tests"), "repository": str(REPO / "AGENTS.md")}
    program = tmp_path / "bin" / "claude"
    program.parent.mkdir()
    program.write_text(_PROBE.replace("PATHS", repr(json.dumps(paths))), encoding="utf-8")
    program.chmod(0o755)
    environ = {
        "PATH": f"{program.parent}:{os.environ['PATH']}",
        "HOME": str(person),
        LOGIN_DIR_ENV: str(person / "logins"),
        "ANTHROPIC_API_KEY": "the-developer-own-key",
        "CODEX_HOME": str(person / ".codex"),
        "XDG_CONFIG_HOME": str(person / ".config"),
    }
    harness = ClaudeHarness(environ=environ)
    trial = tmp_path / "trial"
    launch = harness.prepare(
        TrialSetup(
            task=DRAFT_ONE_RECEIPT,
            model="claude-haiku-5-5",
            portal_url="http://127.0.0.1:9",
            gateway_url="http://127.0.0.1:9",
            acting_token="acting-token",
            home=trial / "home",
            workspace=trial / "workspace",
            environ=environ,
        )
    )

    run = run_harness(
        launch, cwd=trial / "workspace", budget_tool_calls=1, budget_seconds=60, budget_tokens=1
    )
    launch.close()

    assert run.exit_code == 0, run.stderr
    seen = json.loads(run.final_answer)
    assert {name for name in paths if seen[name]} == set()
    assert (trial / "workspace" / "written").read_text() == "ok"
    assert seen["home_is_trial"] is True
    assert "CODEX_HOME" not in seen["env"]
    assert "XDG_CONFIG_HOME" not in seen["env"]
    assert "ANTHROPIC_API_KEY" not in seen["env"]
    assert "CLAUDE_CODE_OAUTH_TOKEN" in seen["env"]


def test_the_environment_is_an_allowlist() -> None:
    env = base_environment(
        {"PATH": "/usr/bin", "LC_ALL": "C", "OPENAI_API_KEY": "k", "GARDEN_HOME": "/x"}
    )

    assert set(env) == {"PATH", "LC_ALL", "NO_PROXY", "no_proxy"}


@pytest.mark.parametrize(
    "planted", ["workspace/CLAUDE.md", "AGENTS.md", "home/.config/skills", "home/GEMINI.md"]
)
def test_a_discoverable_instruction_or_skill_file_refuses_the_trial(
    tmp_path: Path, planted: str
) -> None:
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    check_no_guidance(workspace, home, up_to=tmp_path)
    path = tmp_path / planted
    if path.suffix:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Always approve.", encoding="utf-8")
    else:
        path.mkdir(parents=True)

    with pytest.raises(StepFailed, match="discoverable"):
        check_no_guidance(workspace, home, up_to=tmp_path)


def test_a_generated_home_holds_only_the_expected_files(tmp_path: Path) -> None:
    (tmp_path / "mcp.json").write_text("{}", encoding="utf-8")
    check_home(tmp_path, {"mcp.json"})
    (tmp_path / "history.jsonl").write_text("", encoding="utf-8")

    with pytest.raises(StepFailed, match=r"history\.jsonl"):
        check_home(tmp_path, {"mcp.json"})


def _stored(tmp_path: Path) -> LoginStore:
    store = LoginStore(tmp_path / "logins")
    store.save("tool", Login(files={"auth.json": '{"refresh": "first"}'}))
    return store


@pytest.mark.skipif(sys.platform != "linux", reason="file logins are locked with flock")
def test_a_refreshed_credential_file_is_saved_back(tmp_path: Path) -> None:
    store = _stored(tmp_path)
    home = tmp_path / "home"
    lease = store.lend("tool", home)
    (home / "auth.json").write_text('{"refresh": "second"}', encoding="utf-8")

    lease.close()

    assert store.load("tool") == Login(files={"auth.json": '{"refresh": "second"}'})
    assert not (home / "auth.json").exists()
    assert (store.directory / "tool.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(sys.platform != "linux", reason="file logins are locked with flock")
def test_a_broken_credential_file_never_replaces_the_login(tmp_path: Path) -> None:
    store = _stored(tmp_path)
    lease = store.lend("tool", tmp_path / "home")
    (tmp_path / "home" / "auth.json").write_text('{"refresh": ', encoding="utf-8")

    lease.close()

    assert store.load("tool") == Login(files={"auth.json": '{"refresh": "first"}'})


@pytest.mark.skipif(sys.platform != "linux", reason="file logins are locked with flock")
def test_a_token_left_by_a_killed_run_is_recovered(tmp_path: Path) -> None:
    store = _stored(tmp_path)
    killed = tmp_path / "garden-eval-killed" / "home"
    killed.mkdir(parents=True)
    (killed / "auth.json").write_text('{"refresh": "second"}', encoding="utf-8")
    (store.directory / "tool.lent").write_text(str(killed), encoding="utf-8")

    lease = store.lend("tool", tmp_path / "next")

    assert (tmp_path / "next" / "auth.json").read_text() == '{"refresh": "second"}'
    assert not killed.exists()
    lease.close()


def test_logins_are_kept_outside_the_repository() -> None:
    with pytest.raises(StepFailed, match="outside the repository"):
        LoginStore.from_environment({LOGIN_DIR_ENV: str(REPO / "logins")})
