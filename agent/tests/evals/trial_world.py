"""A stand-in trial world, so tests can drive the real model-run entry point without a stack.

The database, the API and the graders are faked. The harness is a small process that replays an
event stream, read by the adapter's own parser through the shared runner.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.evals import model_trials
from tests.evals.grading import GraderResult
from tests.evals.harnesses.agy import AgyHarness
from tests.evals.harnesses.base import HarnessEvent, Launch, TrialSetup
from tests.evals.harnesses.claude import ClaudeHarness
from tests.evals.harnesses.codex import CodexHarness
from tests.evals.harnesses.dsh import DshHarness
from tests.evals.harnesses.logins import LOGIN_DIR_ENV
from tests.evals.harnesses.native import NativeHarness, TurnSpec
from tests.evals.harnesses.opencode import OpenCodeHarness
from tests.evals.task_types import EvalTask
from tests.shared.stack import Services

# Writes the recorded lines, then waits or exits as asked.
_REPLAY = """
import sys, time
from pathlib import Path
for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    print(line, flush=True)
time.sleep(float(sys.argv[2]))
raise SystemExit(int(sys.argv[3]))
"""


def replay_launch(
    setup: TrialSetup,
    lines: Sequence[str],
    parse: Callable[[str], list[HarnessEvent]],
    *,
    hang: float = 0,
    exit_code: int = 0,
    secrets: tuple[str, ...] = (),
) -> Launch:
    stream = setup.home.parent / "replay.jsonl"
    stream.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return Launch(
        command=[sys.executable, "-c", _REPLAY, str(stream), str(hang), str(exit_code)],
        env={},
        parse=parse,
        secrets=secrets,
    )


class ReplayDsh(DshHarness):
    """The dsh adapter with the real process replaced by a replayed stream per trial."""

    def __init__(
        self,
        streams: dict[int, Sequence[str]],
        *,
        hang: dict[int, float] | None = None,
        upstream_key: str = "",
    ) -> None:
        super().__init__(upstream_key=upstream_key)
        self.streams = streams
        self.hang = hang or {}
        self.prepared: list[TrialSetup] = []

    def prepare(self, setup: TrialSetup) -> Launch:
        number = len(self.prepared) + 1
        self.prepared.append(setup)
        return replay_launch(
            setup,
            self.streams[number],
            self.launch_parser(),
            hang=self.hang.get(number, 0),
            secrets=(*self.secrets, setup.acting_token),
        )

    def gateway_tokens(self, api_url: str, acting_token: str) -> int | None:
        return None


@contextmanager
def refusing_upstream(status: int, body: str) -> Generator[str]:
    """A model upstream on loopback that answers every request with one refusal."""

    class Refuse(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Refuse)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()


def fake_trial_world(
    monkeypatch: pytest.MonkeyPatch, *, graders_pass: Callable[[str], bool] = lambda _: True
) -> None:
    """Replace the database, API, artifacts and graders of a model trial."""

    class FakeServices:
        def stop_all(self) -> None:
            return None

    def database(_database: str, *, template: str | None = None) -> None:
        return None

    def drop(_database: str) -> None:
        return None

    def start_api(
        _database: str,
        _files_root: Path,
        log_path: Path,
        _environ: dict[str, str],
        _services: Services,
        **_options: object,
    ) -> str:
        log_path.write_text("", encoding="utf-8")
        return "http://127.0.0.1:9"

    def grade(
        task: EvalTask, _api_url: str, _token: str, *, answer: str, **_options: object
    ) -> list[GraderResult]:
        verdict = "pass" if graders_pass(answer) else "fail"
        return [GraderResult(grader.id, verdict, f"scripted {verdict}") for grader in task.graders]

    def no_claims(_api_url: str, _token: str) -> dict[str, object]:
        return {}

    def no_artifacts(**_options: object) -> list[dict[str, object]]:
        return []

    monkeypatch.setattr(model_trials, "Services", FakeServices)
    monkeypatch.setattr(model_trials.runner, "new_database", database)
    monkeypatch.setattr(model_trials.runner, "start_api", start_api)
    monkeypatch.setattr(model_trials.runner, "drop_owned_database", drop)
    monkeypatch.setattr(model_trials.runner, "grade_task", grade)
    monkeypatch.setattr(model_trials, "snapshot_claims", no_claims)
    monkeypatch.setattr(model_trials, "collect_trial_artifacts", no_artifacts)


class ReplayNative(NativeHarness):
    """A native adapter with the real process replaced by a replayed stream per trial."""

    trial_parent = None

    def __init__(
        self,
        login_dir: Path,
        streams: dict[int, Sequence[str]],
        *,
        hang: dict[int, float] | None = None,
        effort: str | None = None,
    ) -> None:
        super().__init__(environ={LOGIN_DIR_ENV: str(login_dir)}, effort=effort)
        self.streams = streams
        self.hang = hang or {}
        self.prepared: list[TrialSetup] = []

    def version(self) -> str:
        return "1.2.3"

    def prepare(self, setup: TrialSetup) -> Launch:
        number = len(self.prepared) + 1
        self.prepared.append(setup)
        spec = TurnSpec(setup.model, self.effort, setup.task.prompt, setup.home)
        launch = replay_launch(
            setup, self.streams[number], self.turn(spec).parse, hang=self.hang.get(number, 0)
        )
        return replace(launch, mcp_servers=frozenset({"garden"}))


class ReplayClaude(ReplayNative, ClaudeHarness):
    pass


class ReplayCodex(ReplayNative, CodexHarness):
    pass


class ReplayAgy(ReplayNative, AgyHarness):
    pass


class ReplayOpenCode(ReplayNative, OpenCodeHarness):
    pass
