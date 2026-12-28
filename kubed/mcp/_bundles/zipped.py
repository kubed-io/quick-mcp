"""An archive's bytes from its members, the same for the same members (BND-7)."""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Mapping

from .contents import ArchiveFailed

# One fixed timestamp and mode for every member, so no file's mtime reaches the zip.
_WHEN = (1980, 1, 1, 0, 0, 0)
_MODE = 0o100644 << 16

# What some system reads as more than a name: a Windows separator or drive, and
# control characters.
_UNSAFE = re.compile(r"[\\:\x00-\x1f\x7f-\x9f]")


def safe(path: str) -> bool:
    """Whether a member at ``path`` stays inside the folder an archive is unpacked in,
    on any system. An empty segment is an absolute path's first."""
    return not _UNSAFE.search(path) and {"", ".", ".."}.isdisjoint(path.split("/"))


def _check(path: str) -> None:
    if not safe(path):
        raise ArchiveFailed(f"unsafe path in the archive: {path!r}")


def zipped(members: Mapping[str, bytes]) -> bytes:
    """A zip of ``members``, by path, sorted, with no directory entries.

    Raises ``ArchiveFailed`` when a path is unsafe."""
    for path in members:
        _check(path)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for path in sorted(members):
            info = zipfile.ZipInfo(path, date_time=_WHEN)
            info.external_attr = _MODE
            info.create_system = 3
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, members[path], compresslevel=9)
    return out.getvalue()
