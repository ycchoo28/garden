"""`garden mcp` through real pipes that start in cp1252, as redirected stdio can on Windows."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

from tests.shared.fake_portal import FakePortal
from tests.shared.paths import AGENT_ROOT

# The last two have UTF-8 bytes that cp1252 cannot decode, and characters it cannot encode.
TEXT = "café, Łódź, 漢字 ✓"
NOTES = "/api/notes"


def test_unicode_goes_both_ways_and_the_server_keeps_answering(
    portal: FakePortal, logged_in_env: dict[str, str]
) -> None:
    portal.extra_paths = {
        NOTES: {
            "post": {
                "operationId": "notes.note.create",
                "x-agent": {"confirm": False, "tool": True, "save": True},
                "x-permission": "files.view",
                "requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}},
            }
        }
    }
    call = {"name": "notes_note_create", "arguments": {"body": {"title": TEXT}}}
    messages: list[dict[str, Any]] = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    stdin = "".join(json.dumps(message, ensure_ascii=False) + "\n" for message in messages)
    env = {**logged_in_env, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}

    result = subprocess.run(
        [sys.executable, "-m", "garden", "mcp"],
        input=stdin.encode("utf-8") + b"\xff\n" + json.dumps(messages[1]).encode() + b"\n",
        capture_output=True,
        env=env,
        cwd=AGENT_ROOT,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    called, ping, not_utf8, last = [
        json.loads(line.decode("ascii")) for line in result.stdout.splitlines()
    ]
    assert called["result"]["structuredContent"]["body"] == {"title": TEXT}
    assert ping["result"] == {}
    assert not_utf8["error"]["code"] == -32700
    assert last["result"] == {}
