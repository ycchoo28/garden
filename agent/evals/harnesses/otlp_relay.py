"""A loopback forwarder for the spans of a sandboxed Garden MCP server.

The MCP server sends its spans here, and the eval runner adds the collector's credentials, so
those never enter a trial.
"""

from __future__ import annotations

import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen


def start_relay(endpoint: str, headers: dict[str, str]) -> str:
    """Serve until the runner exits, and return the endpoint to send spans to."""

    class Forward(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            forwarded = {**headers, "Content-Type": self.headers.get("Content-Type", "")}
            status = 502
            with (
                suppress(OSError),
                urlopen(Request(endpoint, data=body, headers=forwarded), timeout=5) as reply,
            ):
                status = reply.status
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Forward)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}/v1/traces"
