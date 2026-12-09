"""The bubblewrap sandbox native harnesses run in. It protects files; it is not a network boundary.

The trial's home and workspace are writable. The system, the harness installation and the Garden
agent package with its Python runtime are read-only. Nothing else of the developer's home exists.
There is no unsandboxed fallback.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from tests.shared.paths import AGENT_ROOT

INSTALL_HINT = (
    "Native harnesses run inside bubblewrap, on Linux only (including WSL). Install it with "
    "`sudo apt-get install bubblewrap`. If it is installed and still fails, unprivileged user "
    "namespaces may be blocked: on Ubuntu 23.10 and later, "
    "`sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`."
)
# What name lookup, TLS and user names need from /etc. The rest stays hidden.
_ETC = (
    "alternatives",
    "ca-certificates",
    "group",
    "host.conf",
    "hosts",
    "ld.so.cache",
    "ld.so.conf",
    "ld.so.conf.d",
    "localtime",
    "nsswitch.conf",
    "passwd",
    "pki",
    "ssl",
)


def sandbox_command(
    command: Sequence[str],
    *,
    writable: Sequence[Path] = (),
    readable: Sequence[Path] = (),
    cwd: Path | None = None,
) -> list[str]:
    """`command` as bubblewrap runs it, seeing only the system and the paths given."""
    args = ["bwrap", "--unshare-all", "--share-net", "--die-with-parent"]
    args += ["--ro-bind", "/usr", "/usr"]
    for name in ("bin", "sbin", "lib", "lib32", "lib64"):
        path = Path("/", name)
        if path.is_symlink():
            args += ["--symlink", os.readlink(path), str(path)]
        elif path.exists():
            args += ["--ro-bind", str(path), str(path)]
    for name in _ETC:
        args += ["--ro-bind-try", f"/etc/{name}", f"/etc/{name}"]
    resolver = Path("/etc/resolv.conf")
    if resolver.exists():
        args += ["--ro-bind", str(resolver.resolve()), str(resolver)]
    args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for path in readable:
        if not path.is_relative_to("/usr"):
            args += ["--ro-bind", str(path), str(path)]
    for path in writable:
        args += ["--bind", str(path), str(path)]
    if cwd is not None:
        args += ["--chdir", str(cwd)]
    return [*args, "--", *command]


def sandbox_problem(environ: dict[str, str]) -> str | None:
    """Why the sandbox cannot be used here, or None."""
    if shutil.which("bwrap", path=environ.get("PATH")) is None:
        return f"bubblewrap (`bwrap`) is not installed. {INSTALL_HINT}"
    try:
        tried = subprocess.run(
            sandbox_command(["/usr/bin/env", "true"]),
            env={"PATH": environ.get("PATH", os.defpath)},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"bubblewrap cannot start: {error}. {INSTALL_HINT}"
    if tried.returncode != 0:
        return f"bubblewrap cannot start: {tried.stderr.strip()}. {INSTALL_HINT}"
    return None


def program_paths(program: Path, environ: dict[str, str]) -> tuple[list[str], list[Path]]:
    """How to start an installed CLI, and what has to be readable for it to run."""
    real = program.resolve()
    readable = [real]
    if "node_modules" in real.parts:
        # An npm package needs its dependencies, which sit beside it.
        readable = [Path(*real.parts[: real.parts.index("node_modules") + 1])]
    if real.suffix not in {".js", ".mjs", ".cjs"}:
        return [str(real)], readable
    node = shutil.which("node", path=environ.get("PATH"))
    if node is None:
        raise FileNotFoundError("Node.js is not installed.")
    runtime = Path(node).resolve()
    return [str(runtime), str(real)], [*readable, runtime.parents[1]]


def python_paths() -> list[Path]:
    """What the Garden MCP server needs: this Python, its packages and the agent's source."""
    paths = [Path(sys.prefix), Path(sys.base_prefix), AGENT_ROOT / "src"]
    # A virtual environment's interpreter is a chain of links, each of which has to resolve.
    link = Path(sys.executable)
    while link.is_symlink():
        link = link.parent / os.readlink(link)
        paths.append(Path(os.path.normpath(link)).parents[1])
    return list(dict.fromkeys(path for path in paths if path != Path("/")))
