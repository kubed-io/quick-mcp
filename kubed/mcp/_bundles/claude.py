"""Claude Code's plugin form: how an archive lays out a plugin (BND-6)."""

from __future__ import annotations

import json
import posixpath
from typing import TYPE_CHECKING

from .. import skills

if TYPE_CHECKING:
    from .contents import Contents


class Claude:
    """Claude Code's form. It holds no rules: Claude Code loads none from a plugin
    (BND-13)."""

    name = "claude"

    def members(self, contents: Contents) -> dict[str, bytes]:
        plugin = contents.plugin
        about = {"name": plugin.name}
        if plugin.description is not None:
            about["description"] = plugin.description
        manifest = json.dumps(about, indent=2, ensure_ascii=False) + "\n"
        found = {".claude-plugin/plugin.json": manifest.encode("utf-8")}
        for name, (_, skill) in contents.skills.items():
            unserved = skills._unserved(skill.files)
            for path, data in skill.files.items():
                if path not in unserved:
                    found[f"skills/{name}/{path}"] = data
        for command in contents.prompts:
            file = command.file
            # The folders and stem its name came from; x.prompt.md is x (PLUG-62).
            stem = file.stem.removesuffix(".prompt")
            found["/".join(("commands", *file.folders, stem)) + ".md"] = (
                command.text.encode("utf-8")
            )
        for agent in contents.agents:
            path = agent.file.path
            # As the file is in the plugin; one listed from elsewhere at agents/<file>.
            if not path.startswith("agents/"):
                path = f"agents/{posixpath.basename(path)}"
            found[path] = agent.text.encode("utf-8")
        return found
