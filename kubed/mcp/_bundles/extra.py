"""Extra files: what a server adds of its own to each plugin's archive (BND-6). They
are read for a request, then placed among whatever members a form lays out."""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastmcp.exceptions import AuthorizationError, NotFoundError

from .. import skills
from .contents import ArchiveFailed
from .zipped import safe

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from ..plugins import Plugin, View

log = logging.getLogger("kubed.mcp.bundles")

# The manifest's folder, which is the form's to write.
_RESERVED = ".claude-plugin"

_SURROGATE = re.compile("[\\ud800-\\udfff]")  # no UTF-8 writes one
_LONGEST = 65535  # bytes, what a zip holds of a name
_SEGMENT = 255  # bytes, what most disks hold of one


@dataclass(frozen=True)
class Extra:
    """One extra file: its path in the archive, the address it was read at, and what
    MCP serves there."""

    path: str
    uri: str
    data: str | bytes


def _holds(path: str) -> bool:
    """Whether an extra file may be at ``path``: stricter than ``safe``, since what it
    refuses here costs one file and not the archive."""
    parts = path.split("/")
    return (
        safe(path)
        and parts[0].casefold() != _RESERVED
        # Windows drops a trailing dot or space, so that the name is another's.
        and all(part == part.rstrip(". ") for part in parts)
        and _SURROGATE.search(path) is None
        and len(path.encode()) <= _LONGEST
        and all(len(part.encode()) <= _SEGMENT for part in parts)
    )


def _fold(path: str) -> str:
    """``path`` as a disk that ignores case and Unicode's normal forms tells names
    apart."""
    return unicodedata.normalize("NFC", path).casefold()


def _left_out(path: str, plugin: Plugin, reason: str) -> None:
    log.warning(
        "bundles: extra file %r of plugin '%s' is left out: %s",
        path,
        plugin.name,
        reason,
    )


class Extras:
    """One ``serve_bundles`` call's ``extra_files``. Hashed by identity, so that two
    calls never share a kept archive."""

    def __init__(
        self,
        server: FastMCP,
        fn: Callable[[Plugin, View], Iterable[tuple[str, str]]],
    ) -> None:
        self._server = server
        self._fn = fn

    async def read(self, plugin: Plugin, view: View) -> tuple[Extra, ...]:
        """The files ``fn`` names for ``plugin``, each read as the running request is
        served it. A path an archive may not hold, and an address the request is not
        served, cost that file alone. What ``fn`` raises goes up, as does a pair that
        is not two strings, and a read that fails is an ``ArchiveFailed``: no archive
        is kept without the file."""
        found: list[Extra] = []
        left_out: list[tuple[str, str]] = []
        for pair in self._fn(plugin, view):
            if not (
                isinstance(pair, (tuple, list))
                and len(pair) == 2
                and all(isinstance(part, str) for part in pair)
            ):
                raise TypeError(f"extra_files gave {pair!r}, not a pair of strings")
            path, uri = pair
            if not _holds(path):
                left_out.append((path, "an archive may not hold that path"))
                continue
            try:
                contents = (await self._server.read_resource(uri)).contents
            # MCP answers a hidden address as a missing one, so no telling them apart.
            except (NotFoundError, skills._Miss):
                reason = "nothing is there for this request"
            except AuthorizationError:
                reason = "the request may not read it"
            except Exception as exc:
                raise ArchiveFailed(
                    f"extra file {path!r} does not read: {uri}: reading it raised "
                    f"{type(exc).__name__}"
                ) from exc
            else:
                if len(contents) == 1:
                    found.append(Extra(path, uri, contents[0].content))
                    continue
                reason = f"it holds {len(contents)} contents, not one"
            left_out.append((path, f"{uri} does not read: {reason}"))
        # Said only of an archive that is kept, so once for its build.
        for path, reason in left_out:
            _left_out(path, plugin, reason)
        return tuple(found)


def _folders(path: str) -> Iterator[str]:
    parts = path.split("/")
    for n in range(1, len(parts)):
        yield "/".join(parts[:n])


def placed(
    extras: Iterable[Extra], plugin: Plugin, taken: Iterable[str]
) -> dict[str, Extra]:
    """By path, the ``extras`` that collide with no path in ``taken`` and none before
    them. Two paths collide when they are one, or one is a folder of the other,
    without regard to case or Unicode's normal form, since some disks have neither."""
    files: dict[str, str] = {}  # a file's folded path, to its path
    folders: dict[str, str] = {}  # a folder's folded path, to a file under it

    def take(path: str) -> None:
        folded = _fold(path)
        files[folded] = path
        for folder in _folders(folded):
            folders.setdefault(folder, path)

    for path in taken:
        take(path)
    found: dict[str, Extra] = {}
    for extra in extras:
        folded = _fold(extra.path)
        above = (files.get(folder) for folder in _folders(folded))
        other = (
            files.get(folded) or folders.get(folded) or next(filter(None, above), None)
        )
        if other is not None:
            _left_out(extra.path, plugin, f"{other!r} is there already")
            continue
        take(extra.path)
        found[extra.path] = extra
    return found
