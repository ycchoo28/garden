"""The environment a harness process starts with: an allowlist, never the developer's own.

Provider keys, `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `XDG_*` and everything else stay out, so a
trial reads nothing of the developer's setup through its environment.
"""

from __future__ import annotations

_PASSED = (
    "PATH",
    "LANG",
    "LANGUAGE",
    "TZ",
    "TERM",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
)
_LOOPBACK = "127.0.0.1,localhost"


def base_environment(environ: dict[str, str]) -> dict[str, str]:
    """The basics every harness gets, with the trial's loopback services kept off any proxy."""
    env = {
        name: value for name, value in environ.items() if name in _PASSED or name.startswith("LC_")
    }
    for name in ("NO_PROXY", "no_proxy"):
        env[name] = f"{env[name]},{_LOOPBACK}" if env.get(name) else _LOOPBACK
    return env
