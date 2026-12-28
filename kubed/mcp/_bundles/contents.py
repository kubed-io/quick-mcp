"""What one plugin serves to a request, gathered from its pin for a form to lay out."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .. import skills
from ..plugins import Plugins

if TYPE_CHECKING:
    from ..plugins import Plugin, _Material, _Pin


@dataclass(frozen=True)
class Contents:
    """One plugin as its pin serves it: its skills by name, each with its catalogue
    key, its commands, agents and rules as the build serves them, and the request's
    gateway prefix with the schemes it writes."""

    plugin: Plugin
    skills: Mapping[str, tuple[str, skills.Skill]]
    prompts: tuple[_Material, ...]
    agents: tuple[_Material, ...]
    rules: tuple[_Material, ...]
    prefix: str | None
    schemes: tuple[str, ...]


def shipped(skill: skills.Skill) -> dict[str, bytes]:
    """The files of ``skill`` an archive holds: those MCP serves, so no hidden path,
    index or manifest."""
    unserved = skills._unserved(skill.files)
    return {path: data for path, data in skill.files.items() if path not in unserved}


class ArchiveFailed(Exception):
    """An archive that cannot be built; its message is the reason."""


def contents(pin: _Pin, plugin: Plugin) -> Contents:
    """What ``pin`` serves of ``plugin``, one of its build's admitted plugins."""
    build = pin.build
    [served] = [s for s in pin.state.current if s.plugin is plugin]
    by_scheme: dict[str, list[_Material]] = {"prompt": [], "agent": [], "rule": []}
    for material in build.files.values():
        if material.served is served:
            by_scheme[material.file.uri.partition("://")[0]].append(material)
    return Contents(
        plugin=plugin,
        # A catalogue key's last segment is its skill's name.
        skills={
            key.rpartition("/")[2]: (key, build.catalogue[key])
            for key in served.catalogue
            if key in build.catalogue
        },
        prompts=tuple(by_scheme["prompt"]),
        agents=tuple(by_scheme["agent"]),
        rules=tuple(by_scheme["rule"]),
        prefix=Plugins._prefix_of(pin.key),
        schemes=Plugins._schemes_in(pin.key),
    )
