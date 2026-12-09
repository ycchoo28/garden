"""Saving a reply that is a file, for the command and the stdio server.

The file's name comes from the portal and is not trusted: it is cut to one plain name, and an
existing file is never overwritten.
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
from contextlib import suppress
from email.message import Message
from itertools import count
from pathlib import Path
from typing import Any

from garden.shared import GardenError

# Most filesystems stop at 255 bytes, and a number may be added to the name.
_MAX_NAME_BYTES = 150
_UNSAFE = re.compile(r'[\x00-\x1f\x7f-\x9f<>:"|?*\ud800-\udfff]')
# Windows reads these names as devices, with any extension.
_DEVICES = re.compile(r"(con|prn|aux|nul|com\d|lpt\d) *(\.|$)", re.IGNORECASE)


def save_download(data: bytes, headers: dict[str, str], *, out: str | None) -> dict[str, Any]:
    """Write the file and say where it is. `out` names a file or a folder; without it the file
    goes into the working folder under the portal's name for it."""
    content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    content_type = content_type or "application/octet-stream"
    name = _server_name(headers.get("content-disposition", "")) or (
        "download" + (mimetypes.guess_extension(content_type) or ".bin")
    )
    target = Path(out).expanduser() if out else Path(name)
    if out and (out.endswith(("/", "\\")) or target.is_dir()):
        target = target / name
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        written = _write_new(target, data)
    except OSError as error:
        raise GardenError(
            title="The downloaded file was not saved",
            detail=f"{target}: {error.strerror or error}",
            fix="Run the command in a folder you may write to, or pass another path to --out.",
        ) from error
    return {
        "path": str(written.absolute()),
        "content_type": content_type,
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _server_name(disposition: str) -> str:
    """The last part of the name in Content-Disposition, made safe, or an empty string."""
    header = Message()
    header["Content-Disposition"] = disposition
    given = ""
    # A malformed header gives no name rather than a failure.
    with suppress(TypeError, ValueError):
        given = header.get_filename() or ""
    name = given.replace("\\", "/").rsplit("/", 1)[-1]
    # A leading dot would hide the file, and Windows drops a trailing dot or space.
    name = _UNSAFE.sub("_", name).strip(" .")
    if _DEVICES.match(name):
        name = f"_{name}"
    suffix = Path(name).suffix
    if len(suffix.encode()) > 20:
        suffix = ""
    stem = name.removesuffix(suffix).encode()[: _MAX_NAME_BYTES - len(suffix.encode())]
    return stem.decode(errors="ignore") + suffix


def _write_new(target: Path, data: bytes) -> Path:
    """Create the file, adding -1, -2 and so on to the name while one is already there."""
    for number in count():
        path = target.with_stem(f"{target.stem}-{number}") if number else target
        try:
            with path.open("xb") as handle:
                handle.write(data)
            return path
        except FileExistsError:
            continue
    raise AssertionError("unreachable")
