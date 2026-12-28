"""Claude Code's plugin form: how an archive lays out a plugin (BND-6)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..plugins import Plugin


class Claude:
    """Claude Code's form."""

    name = "claude"

    def members(self, plugin: Plugin) -> dict[str, bytes]:
        about = {"name": plugin.name}
        if plugin.description is not None:
            about["description"] = plugin.description
        manifest = json.dumps(about, indent=2, ensure_ascii=False) + "\n"
        return {".claude-plugin/plugin.json": manifest.encode("utf-8")}
