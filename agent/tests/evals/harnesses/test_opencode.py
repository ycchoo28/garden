"""What only OpenCode needs: its private server's helper and a login kept in a database."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from evals.harnesses.logins import LOGIN_DIR_ENV, Login
from evals.harnesses.opencode import OpenCodeHarness
from tests.shared.paths import AGENT_ROOT
from tests.shared.transcript import StepFailed

HELPER = AGENT_ROOT / "evals" / "harnesses" / "opencode_turn.py"
CREDENTIALS = ".garden-eval/credentials.json"

# Stands in for `opencode`: `serve` has an MCP server that failed to connect, and `run` would
# leave a mark.
FAKE_OPENCODE = """
import json, pathlib, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

if sys.argv[1] == "run":
    pathlib.Path(__file__).with_name("asked-the-model").touch()
    sys.exit(0)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = json.dumps({"data": [{"name": "garden", "status": {"status": "failed"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

server = HTTPServer(("127.0.0.1", 0), Handler)
print(f"server listening on http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
"""


def test_the_model_is_never_asked_when_the_garden_tools_do_not_connect(tmp_path: Path) -> None:
    fake = tmp_path / "opencode.py"
    fake.write_text(FAKE_OPENCODE, encoding="utf-8")
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("List my claims.", encoding="utf-8")

    ran = subprocess.run(
        [sys.executable, "-I", str(HELPER), sys.executable, str(fake), "run"],
        env={
            **os.environ,
            "GARDEN_EVAL_PROMPT_FILE": str(prompt),
            "GARDEN_EVAL_CREDENTIALS_FILE": str(tmp_path / "none.json"),
            "GARDEN_EVAL_MCP_SERVERS": "garden",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    last = json.loads(ran.stdout.splitlines()[-1])
    assert (ran.returncode, last["type"]) == (1, "eval.failed")
    assert "never connected" in last["message"]
    assert not (tmp_path / "asked-the-model").exists()


def _database(home: Path, token: str) -> None:
    path = home / ".local" / "share" / "opencode" / "opencode.db"
    path.parent.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "CREATE TABLE credential (id text, integration_id text, label text, value text, "
            "active integer, time_created integer)"
        )
        for row in (("cred_eval", "anthropic"), ("cred_other", "someone-else")):
            connection.execute(
                "INSERT INTO credential VALUES (?, ?, 'eval', ?, 1, 0)",
                (*row, json.dumps({"type": "oauth", "refresh": token})),
            )


def test_a_token_refreshed_in_the_database_is_saved_back(tmp_path: Path) -> None:
    harness = OpenCodeHarness(environ={LOGIN_DIR_ENV: str(tmp_path / "logins")})
    stored = [{"id": "cred_eval", "integrationID": "anthropic", "value": {"refresh": "old"}}]
    harness.logins.save("opencode", Login(files={CREDENTIALS: json.dumps(stored)}))
    home = tmp_path / "home"

    lease = harness.logins.lend("opencode", home, refresh=harness.refreshed_login)
    _database(home, "new-refresh-token")
    lease.close()

    kept = harness.logins.load("opencode")
    assert kept is not None
    entries = json.loads(kept.files[CREDENTIALS])
    # Only the login's own credential, whatever else the trial stored.
    assert [entry["id"] for entry in entries] == ["cred_eval"]
    assert entries[0]["value"]["refresh"] == "new-refresh-token"


def test_an_effort_is_the_name_of_a_model_variant(tmp_path: Path) -> None:
    environ = {LOGIN_DIR_ENV: str(tmp_path)}
    assert OpenCodeHarness(environ=environ, effort="minimal").effort == "minimal"
    with pytest.raises(StepFailed):
        OpenCodeHarness(environ=environ, effort="high;rm")
