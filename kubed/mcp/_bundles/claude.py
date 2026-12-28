"""Claude Code's plugin form: how an archive lays out a plugin (BND-6), and how a link
to one of its files is written (BND-10)."""

from __future__ import annotations

import functools
import json
import posixpath
from collections.abc import Callable, Container
from typing import TYPE_CHECKING

from .._media import text_of
from . import arguments
from .contents import shipped
from .extra import placed
from .links import links

if TYPE_CHECKING:
    from .contents import Contents


def _skill_path(name: str, file: str) -> str:
    return f"skills/{name}/{file}"


def _from(folder: str) -> Callable[[str], str]:
    """A path written relative to ``folder``, "" being the plugin's root."""
    return functools.partial(posixpath.relpath, start=folder or ".")


def _from_root(path: str) -> str:
    return f"${{CLAUDE_PLUGIN_ROOT}}/{path}"


def _in_agents(path: str) -> bool:
    return path.startswith("agents/")


def _free(path: str, taken: Container[str]) -> str:
    """``path``, or when it is ``taken`` the first free of ``<stem>-2``, ``<stem>-3``
    and on."""
    stem, extension = posixpath.splitext(path)
    free, n = path, 2
    while free in taken:
        free, n = f"{stem}-{n}{extension}", n + 1
    return free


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
        # Every path is laid out before any link is written, since a link may be to an
        # extra file, and which of those are placed depends on the paths taken. A text
        # comes with how a link is written in it; the rest goes in as it is.
        laid: dict[str, tuple[str | bytes, Callable[[str], str] | None]] = {
            ".claude-plugin/plugin.json": (manifest, None)
        }
        for name, (_, skill) in contents.skills.items():
            # Relative to the skill's folder, whichever of its files the link is in.
            relative = _from(f"skills/{name}")
            for file, data in shipped(skill).items():
                text = text_of(file, data)
                # A binary file goes in as served (BND-9).
                laid[_skill_path(name, file)] = (
                    (data, None) if text is None else (text, relative)
                )
        for command in contents.prompts:
            file = command.file
            # The folders and stem its name came from; x.prompt.md is x (PLUG-62).
            stem = file.stem.removesuffix(".prompt")
            path = "/".join(("commands", *file.folders, stem)) + ".md"
            laid[path] = (arguments.local(command.text), _from_root)
        # Those listed from elsewhere come last, so none takes the path of a file under
        # agents/. The sort is stable, so each group keeps the order it is served in.
        for agent in sorted(contents.agents, key=lambda a: not _in_agents(a.file.path)):
            path = agent.file.path
            if not _in_agents(path):
                path = _free(f"agents/{posixpath.basename(path)}", laid)
            laid[path] = (agent.text, _from_root)
        # Last, so that none takes the path of one of the plugin's own files.
        extras = placed(contents.extra, plugin, laid)
        for path, extra in extras.items():
            data = extra.data
            if path.startswith(("commands/", "agents/")):
                relative = _from_root  # Claude Code loads it as a command or an agent.
            else:
                # The model reads it by its path, where Claude Code fills no variable.
                relative = _from(posixpath.dirname(path))
            laid[path] = (data, relative if isinstance(data, str) else None)
        linked = links(contents, _skill_path, extras)
        found: dict[str, bytes] = {}
        for path, (data, written) in laid.items():
            if written is not None:
                data = linked.write(data, written)
            found[path] = data.encode("utf-8") if isinstance(data, str) else data
        return found
