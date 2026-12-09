"""A reply that is a file: saved on this computer by the command and the stdio server."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from garden.engine import Engine, PortalClient
from garden.mcp import handle
from tests.shared.fake_portal import GOOD_TOKEN, FakePortal
from tests.shared.garden_cli import as_json, run_garden

SHA = "cd" * 32
# Bytes that are not UTF-8, so reading them as text would change them.
PNG = b"\x89PNG\r\n\x1a\n\x00\xff\xfe"
HEADERS = {"Content-Type": "image/png", "Content-Disposition": "attachment"}


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "work" / "inner"
    folder.mkdir(parents=True)
    monkeypatch.chdir(folder)
    return folder


def _read(engine: Engine) -> dict[str, Any]:
    params = {"name": "files_file_read", "arguments": {"sha256": SHA}}
    reply = handle(engine, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
    assert reply is not None
    return reply["result"]


def test_a_downloaded_file_is_saved_and_described(
    portal: FakePortal, engine: Engine, work: Path
) -> None:
    portal.files[SHA] = (HEADERS, PNG)

    result = _read(engine)

    assert result["isError"] is False
    assert result["structuredContent"] == {
        "path": str(work / "download.png"),
        "content_type": "image/png",
        "size_bytes": len(PNG),
        "sha256": hashlib.sha256(PNG).hexdigest(),
    }
    assert (work / "download.png").read_bytes() == PNG


def test_a_download_never_overwrites_a_file(portal: FakePortal, engine: Engine, work: Path) -> None:
    portal.files[SHA] = (HEADERS, PNG)
    (work / "download.png").write_bytes(b"mine")

    saved = _read(engine)["structuredContent"]["path"]

    assert saved == str(work / "download-1.png")
    assert (work / "download.png").read_bytes() == b"mine"


@pytest.mark.parametrize("content_type", ["text/plain; charset=utf-8", "application/json"])
def test_a_stored_text_or_attachment_is_a_file_even_when_it_reads_as_json(
    portal: FakePortal, engine: Engine, work: Path, content_type: str
) -> None:
    portal.files[SHA] = (
        {"Content-Type": content_type, "Content-Disposition": "attachment"},
        b'{"a": 1}',
    )

    saved = Path(_read(engine)["structuredContent"]["path"])

    assert saved.read_bytes() == b'{"a": 1}'


@pytest.mark.parametrize(
    ("disposition", "name"),
    [
        ('attachment; filename="report.pdf"', "report.pdf"),
        ('attachment; filename="../../escape.txt"', "escape.txt"),
        ('attachment; filename="/etc/passwd"', "passwd"),
        ('attachment; filename="C:\\\\Windows\\\\evil.exe"', "evil.exe"),
        ("attachment; filename*=UTF-8''..%2F..%2F%E6%BC%A2.txt", "漢.txt"),
        ('attachment; filename=".bashrc"', "bashrc"),
        ('attachment; filename="CON.txt"', "_CON.txt"),
        ('attachment; filename="a:b|c?.txt"', "a_b_c_.txt"),
        ('attachment; filename=".."', "download.png"),
        ("attachment; filename*=UTF-8''%00", "_"),
        (f'attachment; filename="{"n" * 400}.png"', f"{'n' * 146}.png"),
        (f"attachment; filename*=UTF-8''{'%E6%BC%A2' * 100}", "漢" * 50),
    ],
)
def test_the_server_filename_cannot_leave_the_folder(
    portal: FakePortal, engine: Engine, work: Path, disposition: str, name: str
) -> None:
    portal.files[SHA] = ({"Content-Type": "image/png", "Content-Disposition": disposition}, PNG)

    saved = _read(engine)["structuredContent"]["path"]

    assert saved == str(work / name)
    assert [path.name for path in work.iterdir()] == [name]
    assert [path.name for path in work.parent.iterdir()] == ["inner"]


def test_the_hosted_endpoint_writes_nothing(portal: FakePortal, work: Path) -> None:
    portal.files[SHA] = ({"Content-Type": "text/plain"}, b"held by the portal")
    engine = Engine(PortalClient(portal.url, token=GOOD_TOKEN), None, hosted_files=True)

    result = _read(engine)

    assert json.loads(result["content"][0]["text"]) == "held by the portal"
    assert list(work.iterdir()) == []


@pytest.mark.parametrize(
    ("out", "saved"),
    [
        (None, "download.png"),
        ("picture.bin", "picture.bin"),
        ("new/folder/picture.png", "new/folder/picture.png"),
        ("existing", "existing/download.png"),
        ("new/", "new/download.png"),
        ("taken.png", "taken-1.png"),
    ],
)
def test_the_command_saves_where_out_says(
    portal: FakePortal,
    logged_in_env: dict[str, str],
    tmp_path: Path,
    out: str | None,
    saved: str,
) -> None:
    portal.files[SHA] = (HEADERS, PNG)
    (tmp_path / "existing").mkdir()
    (tmp_path / "taken.png").write_bytes(b"mine")
    flags = [] if out is None else ["--out", out]

    result = run_garden(
        logged_in_env, "files", "file", "read", "--sha256", SHA, "--json", *flags, cwd=tmp_path
    )

    assert result.returncode == 0, result.stderr
    assert as_json(result.stdout)["path"] == str(tmp_path / saved)
    assert (tmp_path / saved).read_bytes() == PNG
    assert (tmp_path / "taken.png").read_bytes() == b"mine"


def test_a_folder_that_cannot_be_written_says_so(
    portal: FakePortal, logged_in_env: dict[str, str], tmp_path: Path
) -> None:
    portal.files[SHA] = (HEADERS, PNG)
    (tmp_path / "a-file").write_bytes(b"")

    result = run_garden(
        logged_in_env,
        "files",
        "file",
        "read",
        "--sha256",
        SHA,
        "--out",
        "a-file/picture.png",
        cwd=tmp_path,
    )

    assert result.returncode == 1
    assert "The downloaded file was not saved" in result.stderr
