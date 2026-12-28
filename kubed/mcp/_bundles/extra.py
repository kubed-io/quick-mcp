"""Extra files: what a server adds of its own to each plugin's archive (BND-6). They
are read for a request, then placed among whatever members a form lays out."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .zipped import safe

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from ..plugins import Plugin, View

log = logging.getLogger("kubed.mcp.bundles")

# The manifest's folder, which is the form's to write.
_RESERVED = ".claude-plugin"


@dataclass(frozen=True)
class Extra:
    """One extra file: its path in the archive, the address it was read at, and what
    MCP serves there."""

    path: str
    uri: str
    data: str | bytes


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
        served it. What ``fn`` raises goes up, and so does a pair that is not two
        strings; a path or an address that will not do costs only its file."""
        found = []
        for pair in self._fn(plugin, view):
            if not (
                isinstance(pair, (tuple, list))
                and len(pair) == 2
                and all(isinstance(part, str) for part in pair)
            ):
                raise TypeError(f"extra_files gave {pair!r}, not a pair of strings")
            path, uri = pair
            if not safe(path) or path.split("/")[0].casefold() == _RESERVED:
                _left_out(path, plugin, "an archive may not hold that path")
                continue
            try:
                result = await self._server.read_resource(uri)
                [content] = result.contents
            except Exception as exc:  # noqa: BLE001 - it costs this file alone
                _left_out(path, plugin, f"{uri} does not read: {type(exc).__name__}")
                continue
            found.append(Extra(path, uri, content.content))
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
    without regard to case, since some disks have none."""
    files: dict[str, str] = {}  # a file's folded path, to its path
    folders: dict[str, str] = {}  # a folder's folded path, to a file under it

    def take(path: str) -> None:
        folded = path.casefold()
        files[folded] = path
        for folder in _folders(folded):
            folders.setdefault(folder, path)

    for path in taken:
        take(path)
    found: dict[str, Extra] = {}
    for extra in extras:
        folded = extra.path.casefold()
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
