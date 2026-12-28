"""Claude Code's plugin form: how an archive lays out a plugin (BND-6), and how a link
to one of its files is written (BND-10)."""

from __future__ import annotations

import functools
import json
import posixpath
from typing import TYPE_CHECKING

from .._media import text_of
from .contents import shipped
from .links import links

if TYPE_CHECKING:
    from .contents import Contents


def _skill_path(name: str, file: str) -> str:
    return f"skills/{name}/{file}"


def _from_root(path: str) -> str:
    return f"${{CLAUDE_PLUGIN_ROOT}}/{path}"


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
        linked = links(contents, _skill_path)
        for name, (_, skill) in contents.skills.items():
            # Relative to the skill's folder, whichever of its files the link is in.
            relative = functools.partial(posixpath.relpath, start=f"skills/{name}")
            for file, data in shipped(skill).items():
                text = text_of(file, data)
                if text is not None:  # a binary file goes in as served (BND-9)
                    data = linked.write(text, relative).encode("utf-8")
                found[_skill_path(name, file)] = data
        for command in contents.prompts:
            file = command.file
            # The folders and stem its name came from; x.prompt.md is x (PLUG-62).
            stem = file.stem.removesuffix(".prompt")
            found["/".join(("commands", *file.folders, stem)) + ".md"] = linked.write(
                command.text, _from_root
            ).encode("utf-8")
        for agent in contents.agents:
            path = agent.file.path
            # As the file is in the plugin; one listed from elsewhere at agents/<file>.
            if not path.startswith("agents/"):
                path = f"agents/{posixpath.basename(path)}"
            found[path] = linked.write(agent.text, _from_root).encode("utf-8")
        return found
