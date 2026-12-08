"""Eval logins: one per native harness, kept outside the repository and apart from everyday ones.

A login is the environment variables and the credential files a harness needs. Credential files
are lent to a trial's home and taken back afterwards, so a token the harness refreshed is kept.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

from tests.shared.paths import REPO
from tests.shared.transcript import StepFailed

LOGIN_DIR_ENV = "GARDEN_EVAL_LOGIN_DIR"
_CREDENTIAL_NAME = re.compile(r"KEY|TOKEN|SECRET", re.IGNORECASE)


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [
            found for item in cast(dict[str, object], value).values() for found in _strings(item)
        ]
    if isinstance(value, list):
        return [found for item in cast(list[object], value) for found in _strings(item)]
    return []


@dataclass(frozen=True)
class Login:
    env: dict[str, str] = field(default_factory=dict[str, str])
    # Credential files, by their path inside the harness's home.
    files: dict[str, str] = field(default_factory=dict[str, str])

    @property
    def secrets(self) -> tuple[str, ...]:
        """Every value to remove from records and logs."""
        found = [value for name, value in self.env.items() if _CREDENTIAL_NAME.search(name)]
        for content in self.files.values():
            try:
                values = _strings(cast(object, json.loads(content)))
            except json.JSONDecodeError:
                values = content.split()
            found.extend(value for value in values if len(value) >= 20)
        return tuple(found)


def refreshed_files(home: Path, login: Login) -> Login:
    """The login with any credential file the harness rewrote. A broken file is ignored."""
    files = dict(login.files)
    for name in files:
        try:
            content = (home / name).read_text(encoding="utf-8")
            if json.loads(content):
                files[name] = content
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
    return replace(login, files=files)


def write_private(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        handle.write(content)


@dataclass
class Lease:
    """A login written into one home. `close` takes the credential files back."""

    login: Login
    release: Callable[[Login], None]
    closed: bool = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.release(self.login)


class LoginStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    @classmethod
    def from_environment(cls, environ: dict[str, str]) -> LoginStore:
        home = Path(environ.get("HOME") or Path.home())
        directory = Path(
            environ.get(LOGIN_DIR_ENV) or home / ".config" / "garden-evals" / "logins"
        ).resolve()
        if directory.is_relative_to(REPO):
            raise StepFailed(f"{LOGIN_DIR_ENV} must be outside the repository.")
        return cls(directory)

    def _path(self, name: str, suffix: str = "json") -> Path:
        return self.directory / f"{name}.{suffix}"

    def load(self, name: str) -> Login | None:
        try:
            stored = cast(
                dict[str, dict[str, str]], json.loads(self._path(name).read_text("utf-8"))
            )
            return Login(env=stored.get("env", {}), files=stored.get("files", {}))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError, AttributeError) as error:
            raise StepFailed(f"The eval login {self._path(name)} cannot be read.") from error

    def save(self, name: str, login: Login) -> None:
        """Replace the stored login in one step, readable only by the developer."""
        self.directory.mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        handle, temporary = tempfile.mkstemp(dir=self.directory, prefix=f".{name}-")
        with open(handle, "w", encoding="utf-8") as file:
            json.dump({"env": login.env, "files": login.files}, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self._path(name))

    def lend(
        self,
        name: str,
        home: Path,
        login: Login | None = None,
        *,
        refresh: Callable[[Path, Login], Login] = refreshed_files,
    ) -> Lease:
        """Write a login's files into `home`. Without `login`, the stored one, saved back after.

        A harness that rotates its refresh token must be the only holder, so a lent login with
        files is locked until it is taken back.
        """
        stored = login is None
        active = self.load(name) if login is None else login
        if active is None:
            raise StepFailed(
                f"There is no eval login for {name}. Run `just agent-eval-login {name}`."
            )
        if not active.files:
            return Lease(active, lambda _: None)

        import fcntl  # Native harnesses are Linux only, and this module is imported everywhere.

        self.directory.mkdir(parents=True, exist_ok=True)
        lock = open(self._path(name, "lock"), "w", encoding="utf-8")  # noqa: SIM115 - held until release
        fcntl.flock(lock, fcntl.LOCK_EX)
        marker = self._path(name, "lent")
        if stored:
            self._recover(name, marker, refresh)
            active = self.load(name) or active
            marker.write_text(str(home), encoding="utf-8")
        for relative, content in active.files.items():
            write_private(home / relative, content)

        def release(_: Login) -> None:
            lease.login = refresh(home, lease.login)
            try:
                if stored:
                    self.save(name, lease.login)
                    marker.unlink(missing_ok=True)
                for relative in lease.login.files:
                    (home / relative).unlink(missing_ok=True)
            finally:
                lock.close()

        lease = Lease(active, release)
        return lease

    def _recover(self, name: str, marker: Path, refresh: Callable[[Path, Login], Login]) -> None:
        """A run that was killed left the login in a trial home, maybe with a newer token."""
        if not marker.exists():
            return
        home = Path(marker.read_text(encoding="utf-8"))
        login = self.load(name)
        if login is not None and home.is_dir():
            self.save(name, refresh(home, login))
            # Only ever a trial's own throwaway home.
            if "garden-eval-" in str(home):
                shutil.rmtree(home, ignore_errors=True)
        marker.unlink()
