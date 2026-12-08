"""Run one OpenCode turn against a private server. It runs inside the sandbox, as a script.

    python -I opencode_turn.py <opencode> run <arguments>

`opencode run --standalone` sends the first model request before the MCP servers have connected,
so the agent would start without Garden's tools. This starts `opencode serve` on a random port
with a random password, imports the eval login's credentials, waits for the tools and only then
sends the prompt to that server. The server ends with the turn.

It adds its own lines to OpenCode's events: `eval.mcp` (the connected servers), `eval.sessions`
(the totals, which OpenCode's own events can leave short) and `eval.failed`.

It uses only the standard library, because the sandbox does not hold the evals package.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

_START_SECONDS = 60
_LONGEST_RETRY_WAIT_SECONDS = 60
_POLL_SECONDS = 5
_LISTENING = re.compile(r"http://127\.0\.0\.1:\d+")


class _Failed(Exception):
    pass


def _emit(kind: str, **fields: object) -> None:
    print(json.dumps({"type": kind, **fields}), flush=True)


class _Server:
    def __init__(self, url: str, password: str) -> None:
        self.url = url
        token = base64.b64encode(f"opencode:{password}".encode()).decode()
        self._headers = {"Authorization": f"Basic {token}"}
        # The server is on loopback, whatever proxy the environment names.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(self, path: str) -> Any:
        request = urllib.request.Request(self.url + path, headers=self._headers)
        with self._opener.open(request, timeout=30) as response:
            return json.load(response)["data"]


def _wait_for_url(process: subprocess.Popen[bytes], log: Path) -> str:
    deadline = time.monotonic() + _START_SECONDS
    while time.monotonic() < deadline and process.poll() is None:
        found = _LISTENING.search(log.read_text(encoding="utf-8", errors="replace"))
        if found:
            return found[0]
        time.sleep(0.05)
    said = log.read_text(encoding="utf-8", errors="replace").strip()[-500:]
    raise _Failed(f"the private OpenCode server did not start. {said}")


def _wait_for_tools(server: _Server, expected: set[str]) -> list[str]:
    """The names of the loaded MCP servers, once every expected one is connected."""
    deadline = time.monotonic() + _START_SECONDS
    while True:
        status = {item["name"]: item["status"]["status"] for item in server.get("/api/mcp")}
        if all(status.get(name) == "connected" for name in expected) and "pending" not in set(
            status.values()
        ):
            return [name for name, state in status.items() if state not in ("failed", "disabled")]
        if time.monotonic() > deadline or "failed" in {status.get(name) for name in expected}:
            listed = ", ".join(f"{name}: {state}" for name, state in status.items()) or "none"
            raise _Failed(f"Garden's tools never connected (MCP servers: {listed}).")
        time.sleep(0.1)


def _long_wait(server: _Server) -> dict[str, Any] | None:
    """The provider's error, if OpenCode will not try again soon."""
    latest = time.time() + _LONGEST_RETRY_WAIT_SECONDS
    for session in server.get("/api/session?limit=100"):
        path = f"/api/session/{session['id']}/message?limit=1&order=desc&type=assistant"
        for message in server.get(path):
            retry = message.get("retry")
            if retry and retry["at"] / 1000 > latest:
                return retry["error"]
    return None


def _run(server: _Server, command: list[str], env: dict[str, str], prompt: bytes) -> int:
    """`opencode run`. A long wait ends it, or the wait would pass for the agent's own time."""
    turn = subprocess.Popen([*command, f"--server={server.url}"], env=env, stdin=subprocess.PIPE)
    assert turn.stdin is not None
    with contextlib.suppress(BrokenPipeError), turn.stdin as stdin:
        stdin.write(prompt)
    while True:
        try:
            return turn.wait(timeout=_POLL_SECONDS)
        except subprocess.TimeoutExpired:
            error = _long_wait(server)
        if error is not None:
            turn.kill()
            turn.wait()
            _emit("error", error=error)
            return 1


def _turn(server: _Server, command: list[str], env: dict[str, str]) -> int:
    # The prompt is on stdin, because `run` puts quotes around a prompt argument.
    prompt = Path(os.environ["GARDEN_EVAL_PROMPT_FILE"]).read_bytes()
    credentials = Path(os.environ["GARDEN_EVAL_CREDENTIALS_FILE"])
    program = command[: command.index("run")]
    if credentials.is_file():
        imported = subprocess.run(
            [*program, "auth", "import", f"--server={server.url}", str(credentials)],
            env=env,
            capture_output=True,
            check=False,
        )
        if imported.returncode != 0:
            raise _Failed("OpenCode did not import the eval login.")
    expected = set(filter(None, os.environ.get("GARDEN_EVAL_MCP_SERVERS", "").split(",")))
    _emit("eval.mcp", servers=_wait_for_tools(server, expected))
    code = _run(server, command, env, prompt)
    keys = ("parentID", "outcome", "cost", "tokens")
    _emit(
        "eval.sessions",
        sessions=[
            {key: session.get(key) for key in keys}
            for session in server.get("/api/session?limit=100")
        ],
    )
    return code


def main() -> int:
    command = sys.argv[1:]
    password = secrets.token_urlsafe(24)
    env = {**os.environ, "OPENCODE_PASSWORD": password}
    with tempfile.TemporaryDirectory() as folder:
        log = Path(folder, "server.log")
        with log.open("wb") as out:
            process = subprocess.Popen(
                [*command[: command.index("run")], "serve", "--hostname=127.0.0.1", "--port=0"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
            )
        try:
            return _turn(_Server(_wait_for_url(process, log), password), command, env)
        except _Failed as failure:
            _emit("eval.failed", message=str(failure))
            return 1
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


if __name__ == "__main__":
    sys.exit(main())
