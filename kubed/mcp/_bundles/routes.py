"""Which plugin each bundle route serves: libraries, names and collisions (BND-3)."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

from .reserved import reserved

if TYPE_CHECKING:
    from ..plugins import Plugin, _Build

log = logging.getLogger("kubed.mcp.bundles")

# Claude Code's name rule for a marketplace and a plugin (BND-3).
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

_KEY = ("bundles", "routes")


@dataclass(frozen=True)
class Routes:
    """The plugin each route serves, by ``(library, plugin name)``."""

    plugins: Mapping[tuple[str, str], Plugin]

    def of(self, library: str) -> tuple[Plugin, ...]:
        """The plugins of ``library``, in the order served."""
        return tuple(p for (name, _), p in self.plugins.items() if name == library)


def usable(name: str) -> bool:
    """Whether ``name`` keeps Claude Code's name rule."""
    return _NAME.fullmatch(name) is not None and ".." not in name


def routes(build: _Build) -> Routes:
    """The routes of ``build``'s admitted plugins, made once per build, when the
    warnings are logged."""
    found = build.kept.get(_KEY)
    if found is None:
        found = build.kept[_KEY] = _resolve(build.admitted)
    return found


def _resolve(admitted: tuple[Plugin, ...]) -> Routes:
    plugins: dict[tuple[str, str], Plugin] = {}
    refused: set[str] = set()
    for plugin in admitted:
        library = plugin.namespace.split("/")[0]
        if not usable(library):
            if library not in refused:
                refused.add(library)
                log.warning(
                    "bundles: library '%s' is left out: its name breaks Claude Code's "
                    "name rule",
                    library,
                )
            continue
        if reserved(library):
            if library not in refused:
                refused.add(library)
                log.warning(
                    "bundles: library '%s' is left out: Claude Code reserves its name "
                    "for a marketplace",
                    library,
                )
            continue
        if not usable(plugin.name):
            log.warning(
                "bundles: plugin '%s' of '%s' is left out: its name breaks Claude "
                "Code's name rule",
                plugin.name,
                plugin.namespace,
            )
            continue
        first = plugins.setdefault((library, plugin.name), plugin)
        if first is not plugin:
            log.warning(
                "bundles: plugin '%s' of '%s' is left out of library '%s': '%s' serves "
                "that name first",
                plugin.name,
                plugin.namespace,
                library,
                first.namespace,
            )
    return Routes(MappingProxyType(plugins))
