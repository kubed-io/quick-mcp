"""Plugins: what a server registers, read the Claude way and served by one rule set.

A server says which plugin to serve, ``mcp.add_plugin(address)``, and this layer does
the rest. A ``PluginLoader`` turns the address into a local folder, and that is all a
loader does: ``LocalLoader`` serves a folder in place, and a loader for any other
scheme is registered with ``mcp.add_loader``. The folder is read here, never by a
loader, as a Claude plugin: ``.claude-plugin/plugin.json`` for its metadata and the
component paths it declares beside or instead of the conventional ``skills/``,
``commands/`` and ``agents/``. What the manifest says is fetched content, never
trusted as a path: a component path that leaves the plugin root is dropped with a
warning naming it.

Each kind is then served by its rules: skills by ``kubed.mcp.skills``, commands as MCP
prompts (``kubed.mcp.prompts``) and agents through the agents extension
(``kubed.mcp.agents``). A server has one provider of each kind, whatever its plugins,
and each reads what its request is pinned to: the plugins served once the request's
view has run, of those its view admits (``mcp.plugin_view``), built once per build key
and reused.
A build runs the server's rewriters (``mcp.add_rewriter``) over the text it serves, from
what was read and never from the disk.
The layout and names are Claude Code's: a skill is one folder below ``skills/`` or a
declared skills folder, or a skills folder that itself holds a ``SKILL.md``, while
commands and agents are files at any depth, each folder adding a name segment, Claude
Code's ``:`` written ``_`` (``commands/db/migrate.md`` is ``db_migrate``). A plugin
added with no namespace is the server's own, its skills under ``skill://<server
name>/``; there is no root, and an empty namespace is refused. Plugins added under one
namespace merge, and a second thing at one address is refused.
"""

from __future__ import annotations

import copy
import inspect
import json
import logging
import os
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, NamedTuple, NoReturn, Protocol, TypeVar, cast, runtime_checkable
from urllib.parse import quote, unquote, urlparse

import anyio
import anyio.lowlevel
from fastmcp import FastMCP
from fastmcp.exceptions import FastMCPError, to_mcp_error
from fastmcp.prompts import Message, Prompt, PromptResult
from fastmcp.prompts.base import InputRequiredPromptResult
from fastmcp.resources import (
    Resource,
    ResourceContent,
    ResourceResult,
    ResourceTemplate,
    TextResource,
)
from fastmcp.server.extensions import MethodBinding
from fastmcp.server.middleware import Middleware
from fastmcp.server.providers import Provider
from fastmcp.tools import Tool
from fastmcp.utilities.versions import VersionSpec, version_sort_key
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS, ElicitRequest, TextContent
from opentelemetry import trace
from pydantic import PrivateAttr

from mcp.shared.exceptions import MCPError

from . import _include, gateway, skills
from ._media import text_of
from ._rewrite import (
    Kind,
    RewriteFailed,
    Rewriter,
    Site,
    name_of,
    qualified_skill,
    run,
    to_mcp_form,
)
from ._tools import TOOL_NAMES, _ResourceTools, _Words
from .agents import (
    EXTENSION_ID,
    META_KEY,
    SETTINGS,
    Agent,
    AgentsExtension,
    parse_agent,
    served_as,
)
from .agents import _strings as _names
from .agents import usable_name as _usable
from .delivery import BinaryPointer, Resolved, SkillCount, _resolved
from .entrypoints import Group
from .prompts import _survives_json, index_meta, read_command
from .protocol import AdvertiseLegacyExtensions
from .request import _warn_once
from .rules import EXTENSION_ID as RULES_ID
from .rules import Rule, RulesExtension, parse_rule, rule_meta
from .rules import entry as rule_entry

__all__ = [
    "LOADERS",
    "AgentFile",
    "AgentMeta",
    "CommandReader",
    "Components",
    "LocalLoader",
    "Plugin",
    "PluginError",
    "PluginLoader",
    "PluginSet",
    "Site",
    "View",
    "read_plugin",
    "to_mcp_form",
]

log = logging.getLogger(__name__)
_T = TypeVar("_T")
# A proxy until a tracer provider is set: what a build's span is made with (TEL-24).
_TRACER = trace.get_tracer("kubed.mcp")

MANIFEST_FILES = (".claude-plugin/plugin.json", "plugin.json")
KINDS = ("skills", "commands", "agents")
# The fields beside a plugin.json that strict: false refuses, as Claude Code does.
COMPONENT_FIELDS = (*KINDS, "hooks", "outputStyles", "themes")
_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")


class PluginError(ValueError):
    """A plugin that is not served, and why."""


# What reads a command file (PLUG-62): ``fn(text, path, name, plugin)`` gives the
# ``Prompt`` to serve under ``name``, or the reason the command is not served.
CommandReader = Callable[[str, str, str, "Plugin"], Prompt | str]

# What adds a server's own keys to an agent's ``_meta`` (PLUG-73): ``fn(name, plugin)``
# with the agent's name in its set and the plugin as it enters the set.
AgentMeta = Callable[[str, "Plugin"], "Mapping[str, object] | None"]


def _read_command(
    reader: CommandReader, text: str, path: str, name: str, plugin: Plugin
) -> Prompt | str:
    """What ``reader`` makes of a command: the one place a reader is called.

    A raise is its reason, its message else its type's name, and a result neither a
    ``Prompt`` nor a ``str`` is a reason too. A ``Prompt`` named otherwise is served
    under ``name``, the layer's (PLUG-62).
    """
    try:
        result = reader(text, path, name, plugin)
    except Exception as exc:  # noqa: BLE001 - a server's reader fails one command, never its plugin (PLUG-62)
        return str(exc) or type(exc).__name__
    if isinstance(result, str):
        return result
    if not isinstance(result, Prompt):
        return f"command_reader returned {type(result).__name__}, not a Prompt or str"
    if result.name != name:
        return result.model_copy(update={"name": name})
    return result


# ---- loaders -----------------------------------------------------------------------


@runtime_checkable
class PluginLoader(Protocol):
    """Turns an address into a local folder holding the plugin, and nothing else.

    ``schemes`` are the address schemes it answers, such as ``("git+https",)``. A
    loader that cannot fetch raises ``PluginError``, ``OSError`` or ``ValueError``
    with the reason.
    """

    schemes: tuple[str, ...]

    def materialise(self, address: str) -> Path: ...


LOADERS = Group("loaders.mcp.kubed.io", scheme_attr="schemes")
# No ``base``: PluginLoader is a Protocol with a data member, which issubclass refuses.


class LocalLoader:
    """A folder on this machine, a path or a ``file://`` URL, served where it is."""

    schemes: tuple[str, ...] = ("file",)

    def materialise(self, address: str) -> Path:
        path = Path(address)
        if _SCHEME.match(address):
            url = urlparse(address)
            if url.netloc not in ("", "localhost"):
                raise PluginError(f"{address} names another host")
            path = Path(unquote(url.path))
        if not path.is_dir():
            raise PluginError(f"{path} is not a folder")
        return path


# ---- the manifest ------------------------------------------------------------------


@dataclass(frozen=True)
class Components:
    """Where each kind is read from, as root-relative paths (``.`` is the root).

    ``skills`` are folders. ``commands`` are folders, whose ``*.md`` files are read at
    any depth, or ``.md`` files; ``agents`` likewise, a folder only by convention.
    ``notes`` name what the manifest or the layout got wrong without failing the
    plugin. ``rules`` is ``("rules",)`` when the root has a ``rules/`` folder, never
    from the manifest (RUL-2).
    """

    skills: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    agents: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    rules: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentFile:
    """One agent a plugin serves in its set (PLUG-74): ``name`` the served name,
    ``path`` its file's from the plugin root, ``/``-separated, and ``renamed`` True when
    it is served as ``<name>@<plugin>`` (PLUG-64)."""

    name: str
    path: str
    renamed: bool = False


@dataclass(frozen=True)
class Plugin:
    """A plugin: its metadata, where it was read from, and what it serves.

    ``namespace`` is the one it is served under. ``skills`` are the ``skill://`` URIs of
    the ``SKILL.md`` of each skill served, ``prompts`` and ``agents`` the names served
    in its set (PLUG-88, PLUG-64). ``skipped`` is each skill folder, command file and
    agent file not served, as its path from the root and the reason, in the order read,
    then the prompts and agents its set skips. ``agent_files`` is each agent served,
    with its file, in path order, and ``rules`` the ``rule://`` URI of each rule served
    in its set, in name order (RUL-12).
    """

    name: str
    description: str | None
    version: str | None
    root: Path
    components: Components
    address: str = ""
    namespace: str = ""
    skills: tuple[str, ...] = ()
    prompts: tuple[str, ...] = ()
    agents: tuple[str, ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()
    agent_files: tuple[AgentFile, ...] = ()
    rules: tuple[str, ...] = ()


def _inside(path: Path, base: Path) -> Path | None:
    """``path`` resolved, or None when it escapes ``base`` or cannot resolve.

    Before Python 3.13 a symlink loop makes ``resolve()`` raise ``RuntimeError``.
    """
    try:
        target = path.resolve()
    except (OSError, RuntimeError):
        return None
    return target if target.is_relative_to(base) else None


def _readable(base: Path, rel: str | Path) -> Path | None:
    """``base / rel`` resolved, when it is a regular file inside ``base``.

    Resolving before comparing refuses a ``..`` that climbs out and a symlink pointing
    out of the tree.
    """
    target = _inside(base / rel, base)
    return target if target is not None and target.is_file() else None


def _inlined(
    plugin: Plugin, base: Path, path: str, text: str, skill_dir: str | None
) -> str:
    """``text``, the file at root-relative ``path``, with its `@` includes inlined
    (PLUG-87): ``skill_dir`` is its skill's folder, ``""`` for the root, None in a
    command. An include left as written is logged, once, as this runs once per read."""

    def read(var: str, rel: str) -> str:
        if var == "CLAUDE_SKILL_DIR":
            if skill_dir is None:
                raise LookupError("${CLAUDE_SKILL_DIR} names no folder in a command")
            rel = _joined(skill_dir, rel)
        target = _readable(base, rel)
        if target is None:
            raise LookupError("no such file inside the plugin")
        try:
            return _decoded(target.read_bytes())
        except (OSError, UnicodeDecodeError) as exc:
            raise LookupError(str(exc) or type(exc).__name__) from exc

    text, left = _include.inline(text, read)
    for include, reason in left:
        log.warning(
            "plugin %s: %s: %s is not inlined: %s", plugin.name, path, include, reason
        )
    return text


def _with_includes(
    plugin: Plugin, base: Path, where: str, skill: skills.Skill
) -> skills.Skill | str:
    """``skill``, its ``SKILL.md`` body's includes inlined (PLUG-87), rebuilt only
    when that changed it; the reason FastMCP refuses the rebuilt one in its place."""
    data = skill.files.get(skills.ENTRY)
    if data is None:
        return skill
    text = data.decode("utf-8") if isinstance(data, bytes) else data
    new = _inlined(plugin, base, _joined(where, skills.ENTRY), text, where)
    if new == text:
        return skill
    try:
        return skills.Skill.from_files({**skill.files, skills.ENTRY: new})
    except ValueError as exc:
        return skills._reason(exc)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _first(*values: object) -> str | None:
    """The first of ``values`` that is a string."""
    return next((value for value in values if isinstance(value, str)), None)


def _strings(value: object, field: str) -> tuple[str, ...] | None:
    """A field that may be written as one string or as a list of them."""
    if value is None:
        return None
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    raise PluginError(f"{field} must be a string or a list of strings")


def _relative(text: str, field: str, notes: list[str]) -> str:
    """``text`` as a root-relative path, or ``""`` when it leaves the root.

    ``.`` and ``./`` name the root. A path that does not start ``./`` is kept, and
    noted: Claude requires the prefix.
    """
    path = text.strip()
    if path in (".", "./"):
        return "."
    relative = path.removeprefix("./").rstrip("/")
    if not relative or path.startswith("/") or ".." in PurePosixPath(relative).parts:
        notes.append(f"{field} path '{path}' leaves the plugin root")
        return ""
    if relative == path.rstrip("/"):
        notes.append(f"{field} path '{path}' does not start with ./")
    return relative


def _declared(data: Mapping, field: str, notes: list[str]) -> tuple[str, ...] | None:
    """The paths a manifest declares for one kind, or None when it declares none."""
    value = data.get(field)
    if field == "commands" and isinstance(value, dict):
        notes.append("commands object map is not served")
        return ()
    found = _strings(value, field)
    if found is None:
        return None
    kept = (_relative(item, field, notes) for item in found)
    paths = tuple(dict.fromkeys(path for path in kept if path))
    if field == "agents":
        for path in paths:
            if not path.endswith(".md"):
                notes.append(f"agents entry '{path}' is not a .md file")
        paths = tuple(path for path in paths if path.endswith(".md"))
    return paths


def _merged(
    sources: Iterable[Mapping], field: str, notes: list[str]
) -> tuple[str, ...] | None:
    """The paths each source declares for one kind, appended in order, or None when
    none declares any."""
    declared = [
        paths
        for source in sources
        if (paths := _declared(source, field, notes)) is not None
    ]
    if not declared:
        return None
    return tuple(dict.fromkeys(path for paths in declared for path in paths))


def _ignores(kind: str, declared: tuple[str, ...]) -> bool:
    """Whether paths ``declared`` for ``kind`` leave its default folder unread.

    A path that is the folder, one inside it, or the root reads it.
    """
    return not any(
        path in (".", kind) or path.startswith(f"{kind}/") for path in declared
    )


def read_plugin(
    root: str | os.PathLike[str], manifest: Mapping[str, object] | None = None
) -> Plugin:
    """The plugin in folder ``root``, from its manifest and the conventions.

    The manifest is the first of ``MANIFEST_FILES`` that is a regular file inside the
    root; a symlink out of it is not read. ``name``, ``description`` and ``version``
    come from it, the name falling back to the folder's. Declared ``skills`` add to the
    conventional ``skills/``; declared ``commands`` and ``agents`` replace their
    folder, noted when it is there. A manifest that is not a JSON object, or a
    component field that is not a string or a list of strings, is refused with
    ``PluginError``.

    ``manifest`` is the plugin's marketplace entry, merged as Claude Code merges it.
    With no ``plugin.json`` it is the manifest, whatever ``strict`` says. Beside one,
    its component paths are appended to the file's, read and checked the same way, and
    with ``strict: false`` an entry naming any component refuses the plugin. Its
    ``name`` and ``description`` win over the file's, the file's ``version`` over its.
    """
    root = Path(root)
    if not root.is_dir():
        raise PluginError(f"{root} is not a folder")
    if manifest is not None and not isinstance(manifest, Mapping):
        raise PluginError("the marketplace entry must be a JSON object")
    base = root.resolve()
    sources: list[Mapping] = []  # plugin.json, then the entry
    data: dict = {}
    for name in MANIFEST_FILES:
        path = _readable(base, name)
        if path is None:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PluginError(f"{name} is not readable JSON: {exc}") from exc
        except RecursionError:
            raise PluginError(f"{name} is nested too deeply to read") from None
        if not isinstance(data, dict):
            raise PluginError(f"{name} must be a JSON object")
        sources.append(data)
        break
    entry: dict = {}
    if manifest is not None:
        entry = dict(manifest)
        named = any(entry.get(field) is not None for field in COMPONENT_FIELDS)
        if sources and entry.get("strict") is False and named:
            raise PluginError(
                "conflicting manifests: both plugin.json and the marketplace entry "
                "specify components, and the entry is strict: false"
            )
        sources.append(entry)

    notes: list[str] = []
    found: dict[str, tuple[str, ...]] = {}
    for kind in KINDS:
        declared = _merged(sources, kind, notes)
        default = (base / kind).is_dir() and _inside(base / kind, base) is not None
        if declared is None:
            found[kind] = (kind,) if default else ()
        elif kind == "skills":
            found[kind] = tuple(dict.fromkeys(((kind,) if default else ()) + declared))
        else:
            found[kind] = declared
            if default and _ignores(kind, declared):
                notes.append(
                    f"Default {kind}/ folder is ignored because the manifest sets "
                    f'"{kind}"'
                )
    # Claude Code shows the entry's name and description; plugin.json's version wins.
    names = (_text(entry.get("name")), _text(data.get("name")))
    return Plugin(
        name=next((name for name in names if _usable(name)), root.name),
        description=_first(entry.get("description"), data.get("description")),
        version=_first(data.get("version"), entry.get("version")),
        root=root,
        components=Components(
            **found,
            notes=tuple(notes),
            rules=(
                ("rules",)
                if (base / "rules").is_dir() and _inside(base / "rules", base)
                else ()
            ),
        ),
    )


# ---- reading each kind -------------------------------------------------------------


def _skill_folders(base: Path, folder: str, notes: list[str]) -> list[tuple[str, Path]]:
    """Each skill in ``folder``, as its name and its folder, as Claude Code finds them
    (PLUG-19).

    A skills folder that itself holds a ``SKILL.md`` is that skill, under its own name.
    Otherwise a skill is a folder directly in ``folder`` that holds one, in name
    order: one level only. A dot folder is not searched, a symlinked folder is not
    entered, and nothing below the first level is opened, so a folder that is no skill
    is silently not one.
    """
    start = base / folder
    if _inside(start, base) is None or not start.is_dir():
        notes.append(f"skills entry '{folder}' is not a folder in the plugin")
        return []
    if (start / skills.ENTRY).is_file():
        return [(start.name, start)]
    found: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(start):
        here = Path(dirpath)
        if here == start:
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            continue
        if skills.ENTRY in filenames:
            found.append((here.name, here))
        dirnames[:] = []
    return sorted(found)


def _md_files(
    base: Path, kind: str, entries: Iterable[str], notes: list[str]
) -> list[tuple[Path, tuple[str, ...], tuple[str, ...]]]:
    """The ``.md`` files each entry names, each with its folders' name segments and
    its place, the segments of its address below the namespace (PLUG-66).

    A listed file is itself, with no segment, placed at its path below ``kind``'s
    folder when the entry starts with it, else at its path below the root: the entry
    decides, never the resolved path. A folder is read at any depth, in path order,
    each folder between it and the file a segment, and each file placed at its path
    below the folder; a dot folder is not read, and a file that resolves outside the
    root is not either.
    """
    found: list[tuple[Path, tuple[str, ...], tuple[str, ...]]] = []
    for entry in entries:
        path = base / entry
        if entry.endswith(".md"):
            if _readable(base, entry) is None:
                notes.append(f"{kind} entry '{entry}' is not in the plugin")
            else:
                parts = PurePosixPath(entry).parts
                found.append((path, (), parts[1:] if parts[0] == kind else parts))
            continue
        if _inside(path, base) is None or not path.is_dir():
            notes.append(f"{kind} entry '{entry}' is not a folder in the plugin")
            continue

        def unlisted(exc: OSError, entry: str = entry) -> None:
            where = Path(exc.filename or base / entry)
            if where.is_relative_to(base):
                entry = where.relative_to(base).as_posix()
            notes.append(f"{kind} entry '{entry}' cannot be listed: {exc}")

        files: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(path, onerror=unlisted):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            here = Path(dirpath)
            files += (
                here / name
                for name in filenames
                if name.endswith(".md")
                and not name.startswith(".")
                and _readable(base, (here / name).relative_to(base))
            )
        for file in sorted(files, key=lambda f: f.relative_to(path).parts):
            place = file.relative_to(path).parts
            found.append((file, place[:-1], place))
    return found


def _rule_files(
    base: Path, notes: list[str]
) -> list[tuple[Path, tuple[str, ...], tuple[str, ...]]]:
    """A plugin's rule files (RUL-2): the ``*.md`` at any depth in ``base/rules``, as
    ``_md_files`` walks a commands folder, each with its folders and its place."""
    return _md_files(base, "rules", ("rules",), notes)


def _namespace(namespace: str | None, server: str) -> str:
    """``namespace`` as served: the server's name for None, else its ``/`` segments.

    There is no root: a blank namespace is refused.
    """
    if namespace is None:
        namespace = server
    trimmed = namespace.strip("/")
    if not trimmed.strip():
        raise ValueError(
            f"namespace {namespace!r} is empty: skills are always under a namespace, "
            "None is the server's name"
        )
    parts = trimmed.split("/")
    if any(part in (".", "..") or not _usable(part) for part in parts):
        raise ValueError(f"namespace {namespace!r} is not a path of usable names")
    return trimmed


@dataclass(frozen=True)
class _File:
    """One command, agent or rule file, as read: kept so a build can re-parse it from
    memory.

    ``path`` is root-relative, ``uri`` the ``prompt://``, ``agent://`` or ``rule://``
    address (PLUG-66) a rewriter is shown, ``data`` the raw bytes and ``text`` them as
    ``read_text`` gives them. ``stem`` and ``folders`` are what ``parse_agent`` names
    it by, and ``place`` the address's segments below the namespace: ``uri`` is
    always ``_file_uri`` of them. ``read_name`` is a prompt's or an agent's name as
    read, which its set may serve otherwise (PLUG-88, PLUG-64), its address then
    following its served name; ``meta`` the keys its set adds to an agent's ``_meta``
    (PLUG-73).
    """

    path: str
    uri: str
    data: bytes
    text: str
    item: Prompt | Agent | Rule
    stem: str
    folders: tuple[str, ...]
    place: tuple[str, ...]
    read_name: str = ""
    meta: Mapping[str, object] = field(default_factory=lambda: MappingProxyType({}))


def _decoded(data: bytes) -> str:
    """``data`` as ``read_text`` gives it: UTF-8, its newlines translated."""
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _file_uri(scheme: str, namespace: str, place: Iterable[str]) -> str:
    """The address of a command, agent or rule file (PLUG-66): its ``place`` under the
    namespace, quoted as a skill's URI is with ``@`` kept too, so a renamed prompt or
    agent is ``<name>@<plugin>.md`` as a client copies it."""
    return f"{scheme}://{quote('/'.join((namespace, *place)), safe='/@')}"


def _at_index(place: Iterable[str], uri: str) -> str | None:
    """Why a file at ``place`` is not served, when its address has a folder index's
    name as a segment, its own name included (PLUG-66, SKL-11); else None."""
    if any(skills._is_index(segment) for segment in place):
        return f"its address {uri} is its folder's index"
    return None


def _joined(*parts: str) -> str:
    """Root-relative path segments joined, the root ``""`` left out."""
    return "/".join(part for part in parts if part)


@dataclass
class _Read:
    """A plugin's kinds, read and checked, before anything is served."""

    catalogue: dict[str, skills.Skill]
    skill_dirs: dict[str, str]
    prompts: list[_File]
    agents: list[_File]
    by_name: dict[str, str]
    prefix: str
    skipped: list[tuple[str, str]]
    rules: list[_File]


class _Skip:
    """Records what a plugin does not serve: its path from the root, and why."""

    def __init__(self, base: Path) -> None:
        self._base = base
        self.skipped: list[tuple[str, str]] = []

    def relative(self, path: Path) -> str:
        return path.relative_to(self._base).as_posix()

    def __call__(self, path: Path, reason: str) -> None:
        self.skipped.append((self.relative(path), reason))


@dataclass(frozen=True)
class _Served:
    """One plugin as served: the plugin, and what it serves of each kind.

    ``skill_dirs`` maps a catalogue key to the skill's root-relative folder (``""``
    for the root). ``by_name`` and ``prefix`` are what its agents were parsed with,
    ``reader`` what its commands were read with, and what a build reads them with.
    ``plugin``, ``prompts``, ``agents`` and ``rules`` are as its set serves them
    (``_enter``); ``read`` and each ``read_`` field as read, before any set.
    """

    plugin: Plugin
    catalogue: Mapping[str, skills.Skill]
    skill_dirs: Mapping[str, str]
    prompts: tuple[_File, ...]
    agents: tuple[_File, ...]
    by_name: Mapping[str, str]
    prefix: str
    reader: CommandReader
    read: Plugin
    read_prompts: tuple[_File, ...]
    read_agents: tuple[_File, ...]
    rules: tuple[_File, ...] = ()
    read_rules: tuple[_File, ...] = ()


def _room(own: int, cap: int | None) -> int | None:
    """What the cap leaves the plugins' skills after the server's ``own``: None for no
    cap (DLV-17)."""
    return None if cap is None else max(0, cap - own)


def _count(
    own: int, plugin: int, cap: int | None, via: str, listed: frozenset[str]
) -> SkillCount:
    """How many skills the listing the mode lists skills in holds, and how many the
    cap cuts, for a server with ``own`` skills of its own and ``plugin`` from its
    plugins (DLV-11, DLV-17): ``resources/list`` under ``mcp``, ``skills/list``
    otherwise. Under ``local`` the plugins' skills are unlisted, and under ``mcp``
    without ``skills`` in ``listed`` no skill is: either way none is cut."""
    if via == "local":
        return SkillCount(own, 0)
    if via == "mcp" and "skills" not in listed:
        return SkillCount(0, 0)
    room = _room(own, cap)
    kept = plugin if room is None else min(room, plugin)
    return SkillCount(own + kept, plugin - kept)


class _Skills(skills.EntryOnlySkillProvider):
    """The server's one skills provider: the skills of the request's build, in the
    order their plugins were added."""

    def __init__(self, plugins: Plugins) -> None:
        super().__init__()
        self._plugins = plugins

    async def load_skills(self) -> dict[str, skills.Skill]:
        return dict((await self._plugins.pinned()).build.catalogue)

    def _lists_rows(self) -> bool:
        return "skills" in _resolved().listed

    def _lists_entries(self) -> bool:
        return _resolved().via == "extension"

    async def _list_resources(self) -> list[Resource]:
        # Listed only as the request lists skills (DLV-8, SKL-8); reads are not.
        if not self._lists_rows():
            return []
        # The rows are the build's, made once with it (PLUG-55); the gate above stays
        # per request. The cap keeps the first ``room`` of them, in the build's order
        # (DLV-17). Counting the room reads the request manifests, never a listing
        # (#86).
        entries = (await self._plugins.pinned()).build.entries
        return list(entries[: await self._room_left()])

    async def _list_skill_entries(self, context: Any) -> Sequence[Any]:
        # skills/list asks this, and skills/get its own _get_skill_entry, so under
        # mcp and local the plugins' skills are unlisted and still answer: it lists
        # none and builds none (DLV-9, DLV-10).
        if not self._lists_entries():
            return []
        # FastMCP gives the entries in the catalogue's order, which is the order rule
        # (DLV-17), and merges, sorts and pages after this: the cut is across the
        # whole listing.
        entries = await super()._list_skill_entries(context)
        owners = (await self._plugins.pinned()).build.owners
        return [
            entry.model_copy(update={"meta": _named(entry.meta, entry.uri, owners)})
            for entry in list(entries)[: await self._room_left()]
        ]

    async def _get_skill_entry(self, uri: str, context: Any) -> Any:
        entry = await super()._get_skill_entry(uri, context)
        if entry is None:
            return None
        owners = (await self._plugins.pinned()).build.owners
        return entry.model_copy(update={"meta": _named(entry.meta, entry.uri, owners)})

    async def _room_left(self) -> int | None:
        """How many of the plugins' skills the cap lets the listing hold, or None."""
        cap = _resolved().max
        if cap is None:
            return None
        return _room(await skills._own_count(self._plugins._server, self), cap)

    async def get_tasks(self) -> list:
        return []  # see _Prompts.get_tasks

    async def _get_resource(
        self, uri: str, version: VersionSpec | None = None
    ) -> Resource | None:
        # A rewritten build holds its indexes, rendered and rewritten when it was
        # made: one it does not hold is missing, never rendered here unrewritten.
        if uri.startswith("skill://") and skills._is_index(uri):
            build = (await self._plugins.pinned()).build
            if build.rewritten:
                return build.indexes.get(uri)
        return await super()._get_resource(uri, version)

    async def children(self, uri: str) -> list[dict] | None:
        """The children of folder ``uri`` (``skills.Folders``), or None."""
        found = await super().children(uri)
        if found is None:
            return None
        return _as_listed(found, (await self._plugins.pinned()).build.owners)


class _Prompts(Provider):
    """The server's one prompts provider: the commands of the request's build."""

    def __init__(self, plugins: Plugins) -> None:
        super().__init__()
        self._plugins = plugins

    async def _list_prompts(self) -> list[Prompt]:
        # Unlisted under local alone, and prompts/get finds every one (DLV-9, DLV-10).
        if _resolved().via == "local":
            return []
        return list((await self._plugins.pinned()).build.prompts)

    async def _get_prompt(
        self, name: str, version: VersionSpec | None = None
    ) -> Prompt | None:
        # Every prompt of the pinned build, listed or not, matched as FastMCP's
        # Provider._get_prompt matches a listed one.
        prompts = (await self._plugins.pinned()).build.prompts
        matching = [p for p in prompts if p.name == name]
        if version:
            matching = [p for p in matching if version.matches(p.version)]
        if not matching:
            return None
        return max(matching, key=version_sort_key)

    async def get_tasks(self) -> list:
        # FastMCP lists every component when a server starts, to find the ones that
        # run as background tasks. Only a tool can, and a plugin serves none, so the
        # listing would only call the view's fn() outside any request (PLUG-53).
        return []


# The schemes of the plugins' files, reserved in a server that has a plugin (PLUG-72).
# Each scheme maps to its kind: the word X-MCP-Listed takes, and a folder's description
# uses (PLUG-77). ``rule`` is reserved from the start.
_FILE_KINDS: Mapping[str, str] = MappingProxyType(
    {"prompt": "prompts", "agent": "agents", "rule": "rules"}
)
_FILE_SCHEMES = tuple(f"{scheme}://" for scheme in _FILE_KINDS)
# "prompt://, agent:// and rule://", as both of PLUG-72's messages name them.
_RESERVED_TEXT = f"{', '.join(_FILE_SCHEMES[:-1])} and {_FILE_SCHEMES[-1]}"


def _reserved(uri: object) -> bool:
    """Whether ``uri``, a URI or a URI template, is under a reserved scheme, compared
    in lowercase and with the whitespace FastMCP drops stripped (PLUG-72). Anything
    but a string is not: FastMCP refuses it on its own terms."""
    if not isinstance(uri, str):
        return False
    scheme, sep, _ = uri.strip().partition("://")
    return bool(sep) and scheme.lower() in _FILE_KINDS


def _own_resource(
    server: FastMCP, matches: Callable[[str], bool], rule: str
) -> str | None:
    """The URI or URI template of the server's first own resource or template whose
    string ``matches``, or None. Read synchronously: ``add_plugin`` and ``add_library``
    are sync, and are called inside running event loops. Without a store to read it
    warns that the server's own resources are not checked against ``rule``."""
    # FastMCP lists a provider's components only by awaiting, and has no public sync
    # read. This is the one place quick-mcp touches LocalProvider's private store.
    components = getattr(server.local_provider, "_components", None)
    if components is None:
        log.warning(
            "FastMCP's LocalProvider has no _components: the server's own resources "
            "are not checked against %s",
            rule,
        )
        return None
    for component in components.values():
        if isinstance(component, Resource):
            uri = str(component.uri)
        elif isinstance(component, ResourceTemplate):
            uri = component.uri_template
        else:
            continue
        if matches(uri):
            return uri
    return None


def _own_reserved(server: FastMCP) -> str | None:
    """The URI or URI template of the server's first own resource or template under a
    reserved scheme, or None (PLUG-72)."""
    return _own_resource(server, _reserved, f"{_RESERVED_TEXT} (PLUG-72)")


def _own_tool(server: FastMCP) -> str | None:
    """The name of the server's first own tool that the plugin layer serves itself
    (DLV-7), or None. Read as ``_own_reserved`` reads the server's resources."""
    components = getattr(server.local_provider, "_components", None)
    if components is None:
        log.warning(
            "FastMCP's LocalProvider has no _components: the server's own tools are "
            "not checked against %s (DLV-7)",
            " and ".join(TOOL_NAMES),
        )
        return None
    for component in components.values():
        if isinstance(component, Tool) and component.name in TOOL_NAMES:
            return component.name
    return None


def _serves_itself(name: str) -> str:
    """Why the server's own ``name`` is refused, as both of DLV-7's messages say it."""
    return (
        f"a server with a plugin or a library serves {name} itself, over every "
        "resource (DLV-6)"
    )


class _Files(Provider):
    """The server's one provider of the plugins' files (PLUG-66 to PLUG-68, RUL-8):
    each prompt, agent and rule of the request's build at its address, its folders'
    children and indexes.

    A file is listed only as the request lists its kind (PLUG-67, DLV-8, DLV-18),
    which no request does for rules unless it names ``rules``; an index and a folder
    never are, and all of them read by URI alone. It answers the schemes of
    ``_FILE_KINDS`` only: ``prompt://``, ``agent://`` and ``rule://``.
    """

    def __init__(self, plugins: Plugins) -> None:
        super().__init__()
        self._plugins = plugins

    async def _list_resources(self) -> list[Resource]:
        listed = _resolved().listed
        build = (await self._plugins.pinned()).build
        return [
            material.resource
            for uri, material in build.files.items()
            if _FILE_KINDS[uri.partition("://")[0]] in listed
        ]

    async def get_tasks(self) -> list:
        return []  # see _Prompts.get_tasks

    async def _get_resource(
        self, uri: str, version: VersionSpec | None = None
    ) -> Resource | None:
        if not uri.startswith(_FILE_SCHEMES):
            return None
        build = (await self._plugins.pinned()).build
        material = build.files.get(uri)
        if material is not None:
            return material.resource
        address, queried, query = uri.partition("?")
        if queried:
            # Only a prompt's address takes a query, ?arguments= (PLUG-82): any other
            # address with one is the plain miss.
            material = build.files.get(address)
            if material is None or not isinstance(material.item, Prompt):
                return None
            rendered = _Rendered(uri=address, name=material.item.name)
            rendered._server, rendered._prompt = self._plugins._server, material.item
            rendered._sent, rendered._query = uri, query
            return rendered
        if not skills._is_index(uri):
            return None
        # A rewritten build holds its indexes, as _Skills reads a skill folder's.
        if build.rewritten:
            return build.indexes.get(uri)
        children = build.folders.get(uri.rpartition("/")[0])
        return None if children is None else skills._index_of(uri, list(children))

    async def children(self, uri: str) -> list[dict] | None:
        """The children of folder ``uri`` (``skills.Folders``), or None."""
        if not uri.startswith(_FILE_SCHEMES):
            return None
        children = (await self._plugins.pinned()).build.folders.get(uri)
        return None if children is None else copy.deepcopy(list(children))


# The reasons of a rendered read's refusals (PLUG-83).
ONLY_ARGUMENTS = "a prompt address takes only ?arguments="
NOT_STRINGS = "?arguments= is not a JSON object of strings"
NOT_FLAT = "it renders more than user text: get it with prompts/get"


class _Unrendered(MCPError, FastMCPError):
    """A rendered read refused: ``-32602`` ``Cannot render '<uri>': <reason>``, the
    address as sent in ``data``, logged by FastMCP at DEBUG, as a miss is (PLUG-83)."""

    def __init__(self, uri: str, reason: str) -> None:
        MCPError.__init__(
            self,
            code=INVALID_PARAMS,
            message=f"Cannot render {uri!r}: {reason}",
            data={"uri": uri},
        )
        self.log_level = logging.DEBUG


def _arguments_in(query: str) -> str | None:
    """The value of the first ``arguments=`` of ``query``, as sent; None when it holds
    anything else, an empty or a nameless part included (PLUG-83)."""
    found: str | None = None
    for part in query.split("&"):
        name, equals, value = part.partition("=")
        if name != "arguments" or not equals:
            return None
        if found is None:
            found = value
    return found


def _given(value: str) -> dict[str, str] | None:
    """The arguments ``value`` gives, percent-decoded once (a ``+`` stays one) and read
    as a JSON object of strings or nulls, less those null or ``""`` (PLUG-26); None
    for any other value."""
    try:
        data = json.loads(unquote(value))
    except (ValueError, RecursionError):  # nested past the decoder's depth
        return None
    if not isinstance(data, dict) or not all(
        v is None or isinstance(v, str) for v in data.values()
    ):
        return None
    return {k: v for k, v in data.items() if v not in (None, "")}


def _asked_for(result: InputRequiredPromptResult) -> list[str]:
    """The names a render asking for input asks for: each form's properties."""
    names: dict[str, None] = {}
    for asked in (result.input_required.input_requests or {}).values():
        if isinstance(asked, ElicitRequest):
            schema = getattr(asked.params, "requested_schema", None) or {}
            names.update(dict.fromkeys(schema.get("properties") or {}))
    return list(names)


def _internal() -> MCPError:
    """What a rendered read that broke answers, as ``prompts/get`` does (PLUG-83)."""
    return MCPError(code=INTERNAL_ERROR, message="Internal server error")


class _Rendered(Resource):
    """A prompt's address read with a query: rendered as ``prompts/get`` renders it,
    in the same request, or refused (PLUG-82, PLUG-83). Never listed, never kept."""

    _server: FastMCP = PrivateAttr()
    _prompt: Prompt = PrivateAttr()
    _sent: str = PrivateAttr()
    _query: str = PrivateAttr()

    async def _read(self) -> ResourceResult:
        sent, prompt = self._sent, self._prompt
        value = _arguments_in(self._query)
        if value is None:
            raise skills._Miss(sent, ONLY_ARGUMENTS)
        given = _given(value)
        if given is None:
            raise _Unrendered(sent, NOT_STRINGS)
        declared = [a.name for a in prompt.arguments or []]
        missing = [
            a.name for a in prompt.arguments or [] if a.required and a.name not in given
        ]
        if missing:
            raise _Unrendered(sent, f"missing {', '.join(missing)}")
        try:
            # Through the server's middleware and view, so each prompt renders in its
            # own dialect, then is prefixed (GW-7).
            result = await self._server.render_prompt(prompt.name, given)
        except (MCPError, FastMCPError) as exc:
            # What prompts/get refuses the caller is named; anything else is internal,
            # its original logged by FastMCP with the read.
            error = to_mcp_error(exc).error
            if error.code == INVALID_PARAMS:
                raise _Unrendered(sent, error.message) from None
            raise _internal() from exc
        except Exception as exc:
            raise _internal() from exc
        if isinstance(result, InputRequiredPromptResult):
            # A resource read is not interactive: the input asked for is missing.
            asked = _asked_for(result) or [n for n in declared if n not in given]
            raise _Unrendered(sent, f"missing {', '.join(asked) or 'input'}")
        texts = []
        for message in result.messages:
            if message.role != "user" or not isinstance(message.content, TextContent):
                raise _Unrendered(sent, NOT_FLAT)
            texts.append(message.content.text)
        content = ResourceContent("\n\n".join(texts), mime_type="text/markdown")
        return ResourceResult([content])


class _Agents(AgentsExtension):
    """The server's one agents extension: the agents of the request's build.

    It also binds ``resources/directory/read`` over every provider on the server
    (``skills.Folders``), so the folders answer from the first plugin, whatever its
    plugins serve (PLUG-68), unless a Skills extension registered before it binds it
    already. It declares nothing more than the agents extension does.
    """

    def __init__(self, plugins: Plugins) -> None:
        super().__init__()
        self._plugins = plugins

    def methods(self) -> Sequence[MethodBinding]:
        return skills._with_directory_read(self, super().methods())

    async def children(self, uri: str) -> list[dict] | None:
        """The children of folder ``uri`` from the server's providers, per request."""
        return await skills._served_children(self.server, uri)

    async def _agents(self) -> tuple[Agent, ...]:
        return (await self._plugins.pinned()).build.agents

    async def _listed(self) -> Sequence[Agent]:
        # Unlisted under local; agents/get still finds each (DLV-9, DLV-10).
        if _resolved().via == "local":
            return ()
        return await self._agents()

    def clone(self) -> _Agents:
        return type(self)(self._plugins)


class _Rules(RulesExtension):
    """The server's one rules extension: the rules of the request's build (RUL-15)."""

    def __init__(self, plugins: Plugins) -> None:
        super().__init__()
        self._plugins = plugins

    async def _entries(self) -> Mapping[str, Mapping[str, Any]]:
        return (await self._plugins.pinned()).build.rules

    def clone(self) -> _Rules:
        return type(self)(self._plugins)


@dataclass(frozen=True)
class _State:
    """What is served: its generation, and the plugins of the set, in order.

    Replaced whole by ``Plugins.serve`` and never changed in place.
    """

    generation: int
    current: tuple[_Served, ...]


# ---- views, builds and the pin -----------------------------------------------------


@dataclass(frozen=True)
class View:
    """What a request is served (PLUG-53): ``admits(plugin)`` says whether a plugin is
    in it, and ``key``, any hashable value, names it.

    ``admits`` runs only when a build is made (PLUG-55), and a build is reused for
    every request with its key, so the key must decide what it admits.
    """

    key: Hashable
    admits: Callable[[Plugin], bool]


def _every(plugin: Plugin) -> bool:
    return True


# The view of a server that sets none: one key, every plugin.
_EVERY = View(None, _every)

# How many builds are kept, the least recently used dropped first (PLUG-55), a
# prefixed one before any with none (GW-6).
BUILDS = 64

# A build key, made by Plugins._key alone.
_Key = tuple[Hashable, ...]

# Whether the running request is an opened bundle route's, whose caller is taken out of
# it (BND-17), and what marks the view part of such a request's build key.
_KNOWS_NOBODY: ContextVar[bool] = ContextVar("kubed_mcp_knows_nobody", default=False)
_NOBODY = object()


class _FileResource(TextResource):
    """A prompt's, agent's or rule's file whose row is its ``_meta`` alone, wherever
    it is listed: FastMCP's ``get_meta`` would add a ``fastmcp`` key to it (PLUG-68)."""

    def to_mcp_resource(self, **overrides: Any):
        return super().to_mcp_resource(**{"_meta": self.meta, **overrides})


@dataclass(frozen=True)
class _Material:
    """One prompt, agent or rule file as a build serves it (PLUG-66): ``text`` what it
    reads as, ``resource`` what a read of its address gives, and ``row`` that resource's
    wire form, its row in its folder (PLUG-68)."""

    served: _Served
    file: _File
    text: str
    resource: _FileResource
    row: Mapping[str, Any]
    item: Prompt | Agent | Rule | None = None  # as built, which ``file.item`` is not


def _material(
    served: _Served, file: _File, item: Prompt | Agent | Rule, text: str
) -> _Material:
    """``file`` as a build serves it, ``item`` its prompt, agent or rule as built and
    ``text`` what it reads as: the one place its resource, and so its row, is made.

    The resource's ``_meta`` is what registers it (PLUG-69, PLUG-70, RUL-10): a
    prompt's ``io.kubed/prompt``, a rule's ``io.kubed/rule``, or everything
    ``agents/get`` gives as an agent's ``_meta``, its served name and its address
    added to ``io.kubed/agent`` (PLUG-85). The row is that alone:
    ``to_mcp_resource(_meta=...)`` leaves out the ``fastmcp`` key FastMCP's
    ``get_meta`` always adds, and the tests that compare a row's whole ``_meta`` guard
    that override.
    """
    if isinstance(item, Rule):
        description = item.description
        meta = rule_meta(item)
    elif isinstance(item, Agent):
        description = _text(item.card.get("description"))
        meta = copy.deepcopy(item.detail["_meta"])
        meta[META_KEY] = {"name": item.name, **meta[META_KEY]}
    else:
        description = item.description
        meta = index_meta(item, text, file.uri)
    resource = _FileResource(
        uri=file.uri,
        name=item.name,
        description=description,
        mime_type="text/markdown",
        text=text,
        meta=meta,
    )
    row = skills._wire(resource.to_mcp_resource())
    return _Material(served, file, text, resource, row, item)


def _addressed_prompt(prompt: Prompt, uri: str, text: str) -> Prompt:
    """``prompt``, read from ``text`` at ``uri``, as it is served: its ``_meta`` gains
    the ``io.kubed/prompt`` its file's row has, its address included, beside any meta
    of its own (PLUG-85)."""
    meta = {**(prompt.meta or {}), **index_meta(prompt, text, uri)}
    return prompt.model_copy(update={"meta": meta})


def _served_prompt(prompt: Prompt, name: str, uri: str, text: str) -> Prompt:
    """``prompt``, read from ``text``, as its set serves it: under ``name``, at ``uri``
    (PLUG-88)."""
    if prompt.name != name:
        prompt = prompt.model_copy(update={"name": name})
    return _addressed_prompt(prompt, uri, text)


def _addressed_agent(agent: Agent, uri: str) -> Agent:
    """``agent`` as it is served at ``uri``: its card's ``_meta["io.kubed/agent"]`` is
    its address, and its definition's gains it (PLUG-85)."""
    card = copy.deepcopy(agent.card)
    detail = copy.deepcopy(agent.detail)
    card["_meta"] = {META_KEY: {"uri": uri}}
    detail.setdefault("_meta", {}).setdefault(META_KEY, {})["uri"] = uri
    return Agent(name=agent.name, card=card, detail=detail)


def _linked(
    served: _Served,
    file: _File,
    item: Prompt | Agent | Rule,
    admitted: tuple[Plugin, ...],
) -> Prompt | Agent | Rule:
    """``item``, an agent served from ``file``, its ``_meta["io.kubed/agent"]``
    ``skills`` resolved for one build (PLUG-33): each name in the ``skills`` of the
    file as read, before any rewriter, as a skill of its own plugin or as
    ``<plugin>:<skill>`` among the ``admitted`` plugins. ``item`` itself when that is
    what it holds already, or when it is not an agent."""
    if not isinstance(item, Agent):
        return item
    read = file.item.detail["_meta"][META_KEY]["frontmatter"]
    found: dict[str, str] = {}
    for name in _names(read.get("skills")):
        uri = served.by_name.get(name) or qualified_skill(admitted, name)
        if uri is not None:
            found[name] = uri
    if item.detail["_meta"][META_KEY]["skills"] == found:
        return item
    detail = copy.deepcopy(item.detail)
    detail["_meta"][META_KEY]["skills"] = found
    return Agent(name=item.name, card=item.card, detail=detail)


def _as_served(file: _File, text: str | None) -> str:
    """What ``file`` reads as: the bytes read unless a build changed its text (None)."""
    return file.data.decode("utf-8") if text is None else text


def _folders_in(material: _Material) -> tuple[str, str, list[tuple[str, int]]]:
    """The scheme and namespace of ``material``'s file, and each folder above it as its
    URI and its depth below the namespace, from the first segment down (PLUG-68,
    PLUG-79): a leading part of the namespace has a negative depth, the namespace's own
    folder 0."""
    file = material.file
    scheme = file.uri.partition("://")[0]
    namespace = material.served.plugin.namespace
    return scheme, namespace, _folders_at(scheme, namespace, file.place)


def _folders_at(
    scheme: str, namespace: str, place: Sequence[str]
) -> list[tuple[str, int]]:
    """Each folder above a file at ``place`` under ``namespace``, as ``_folders_in``
    gives them."""
    segments = namespace.split("/")
    leading = [
        (_file_uri(scheme, "/".join(segments[:n]), ()), n - len(segments))
        for n in range(1, len(segments))
    ]
    folders = [
        (_file_uri(scheme, namespace, place[:depth]), depth)
        for depth in range(len(place))
    ]
    return leading + folders


def _read_place(material: _Material) -> tuple[str, ...]:
    """The place ``material``'s file was read at: its own, unless it is a prompt or an
    agent its set renamed (PLUG-88, PLUG-64), whose address is its served name's."""
    file, served = material.file, material.served
    if isinstance(file.item, Rule) or file.item.name == file.read_name:
        return file.place
    agent = isinstance(file.item, Agent)
    read = served.read_agents if agent else served.read_prompts
    return next(f for f in read if f.path == file.path).place


def _folder_rows(materials: Iterable[_Material]) -> dict[str, tuple[dict, ...]]:
    """Each folder of ``materials``, as its children's rows sorted by URI (PLUG-68,
    PLUG-79, PLUG-80).

    A folder is every one a file sits in, from the first segment of its namespace
    down, and each is a row in the folder above it, named by its path below the
    scheme. A folder inside a namespace is described as a folder in that namespace,
    the first plugin's when two share it; a leading part above every namespace it
    holds, as a folder in its own path.
    """
    rows: dict[str, dict] = {}  # each folder's own row
    leading: dict[str, dict] = {}  # each leading part's row, unless a folder inside
    children: dict[str, dict[str, dict]] = {}  # folder -> child URI -> row
    for material in materials:
        file = material.file
        scheme, namespace, folders = _folders_in(material)
        kind = _FILE_KINDS[scheme]
        for uri, depth in folders:
            children.setdefault(uri, {})
            if depth < 0:
                name = "/".join(namespace.split("/")[:depth])
                leading.setdefault(
                    uri, skills._folder(uri, name, f"A folder of {kind} in {name}")
                )
            elif uri not in rows:
                name = _joined(namespace, *file.place[:depth])
                rows[uri] = skills._folder(
                    uri, name, f"A folder of {kind} in {namespace}"
                )
        parent = file.uri.rpartition("/")[0]
        children[parent].setdefault(file.uri, dict(material.row))
    for uri, row in {**leading, **rows}.items():
        parent = uri.rpartition("/")[0]
        if parent in children:
            # A file and a folder never share an address: the set refuses it (PLUG-80).
            children[parent].setdefault(uri, row)
    return {
        uri: tuple(sorted(found.values(), key=lambda row: row["uri"]))
        for uri, found in children.items()
    }


@dataclass(frozen=True)
class _Build:
    """What one build key is served: the admitted plugins and what they serve.

    ``files`` is each prompt, agent and rule file served, by its address, and
    ``folders`` each of their folders' children (PLUG-66, PLUG-68), rewritten or not.
    ``entries`` is each skill's ``SKILL.md`` row, as ``resources/list`` shows it
    (SKL-8), made with the build. ``owners`` is the plugin that serves each skill's
    root and each prompt, agent or rule folder, by URI, made with the build: what a
    read's labels are looked up in.
    """

    admitted: tuple[Plugin, ...]
    catalogue: Mapping[str, skills.Skill]
    prompts: tuple[Prompt, ...]
    agents: tuple[Agent, ...]
    rewritten: bool  # the rewriter chain was not empty
    indexes: Mapping[str, TextResource | None]
    files: Mapping[str, _Material] = field(default_factory=lambda: MappingProxyType({}))
    folders: Mapping[str, tuple[dict, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    entries: tuple[skills.SkillFileResource, ...] = ()
    owners: Mapping[str, Plugin] = field(default_factory=lambda: MappingProxyType({}))
    # Each rule's entry (RUL-16) by its address, made from the text served.
    rules: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    # What other areas make once for this build, by a key of theirs: dropped with the
    # build, so what they keep is bounded as builds are (PLUG-55, BND-16).
    kept: dict[Hashable, Any] = field(
        default_factory=dict, init=False, compare=False, repr=False
    )


def _rule_entries(materials: Iterable[_Material]) -> Mapping[str, Mapping[str, Any]]:
    """The entry of each rule among ``materials``, by address, over the bytes a read of
    it returns (RUL-16)."""
    return MappingProxyType(
        {
            m.file.uri: rule_entry(m.item, m.file.uri, m.text.encode("utf-8"))
            for m in materials
            if isinstance(m.item, Rule)
        }
    )


@dataclass(frozen=True)
class _ReadLabels:
    """What telemetry labels a read of a file the layer serves with: its ``pattern``,
    and the ``library`` and ``plugin`` that serve it."""

    pattern: str
    library: str
    plugin: str


def _owners(
    admitted: Iterable[_Served],
    catalogue: Mapping[str, skills.Skill],
    materials: Iterable[_Material],
) -> Mapping[str, Plugin]:
    """The plugin that owns each skill's root, of the skills ``catalogue`` holds, and
    each prompt, agent or rule folder of ``materials``: the first plugin with a file in
    it."""
    owners: dict[str, Plugin] = {}
    for served in admitted:
        for key in served.catalogue:
            if key in catalogue:
                owners[skills._root(key)] = served.plugin
    for material in materials:
        for uri, _ in _folders_in(material)[2]:
            owners.setdefault(uri, material.served.plugin)
    return MappingProxyType(owners)


def _named(
    meta: Mapping[str, Any] | None, uri: object, owners: Mapping[str, Plugin]
) -> dict[str, Any] | None:
    """``meta`` with the plugin that serves the skill whose ``SKILL.md`` is ``uri``
    named under ``skills.META_KEY`` (PLUG-86), or ``meta`` as it is for a skill no
    plugin serves."""
    owner = owners.get(str(uri).removesuffix(f"/{skills.ENTRY}"))
    if owner is None:
        return None if meta is None else dict(meta)
    return {**(meta or {}), skills.META_KEY: {"plugin": owner.name}}


def _as_listed(children: Iterable[dict], owners: Mapping[str, Plugin]) -> list[dict]:
    """A skill folder's ``children``, the skill's ``SKILL.md`` naming its plugin as its
    ``resources/list`` row does (SKL-12)."""
    rows = []
    for child in children:
        root, _, name = child["uri"].rpartition("/")
        if name == skills.ENTRY and root in owners:
            child = {**child, "_meta": _named(child.get("_meta"), child["uri"], owners)}
        rows.append(child)
    return rows


_INDEXES = (skills.INDEX_MD, skills.INDEX_JSON)


def _pattern(scheme: str, rel: Sequence[str]) -> str:
    """The pattern a read ``rel`` below an owner has, ``rel`` its segments."""
    if rel and rel[-1] in _INDEXES:
        return f"{scheme}://{{library}}/{{path}}/{rel[-1]}"
    if scheme == "skill" and list(rel) in ([skills.ENTRY], [skills.MANIFEST]):
        return f"skill://{{library}}/{{path}}/{rel[0]}"
    return f"{scheme}://{{library}}/{{path}}"


def _labels(build: _Build, uri: str) -> _ReadLabels | None:
    """The labels of a read of ``uri``, or None when it is not the build's: a served
    prompt, agent or rule file, or anything strictly below a skill's root or a served
    folder. It reads ``build.files`` and ``build.owners`` only."""
    scheme, sep, rest = uri.partition("://")
    if not sep:
        return None
    if (material := build.files.get(uri)) is not None:
        return _labelled(_pattern(scheme, ()), material.served.plugin)
    parts = rest.split("/")
    for depth in range(len(parts) - 1, 0, -1):
        owner = build.owners.get(f"{scheme}://{'/'.join(parts[:depth])}")
        if owner is not None:
            return _labelled(_pattern(scheme, parts[depth:]), owner)
    return None


def _labelled(pattern: str, plugin: Plugin) -> _ReadLabels:
    return _ReadLabels(pattern, plugin.namespace.partition("/")[0], plugin.name)


@dataclass(frozen=True)
class _Pin:
    """What one request reads: the state, view and key it was pinned with, and the
    build."""

    state: _State
    view: View
    key: _Key
    build: _Build


@dataclass
class _Slot:
    """One request's pin, made by its first reader and shared with the rest."""

    done: anyio.Event | None = None
    pin: _Pin | None = None
    error: Exception | None = None


# Each server's slot for the request running, opened by _PinScope.
_PINS: ContextVar[dict[Plugins, _Slot] | None] = ContextVar(
    "kubed_mcp_pins", default=None
)


class _PinScope(Middleware):
    """Opens a request's pin slot for one server's plugins, and fails the request
    when pinning failed.

    A request made inside another, a tool's ``ctx.read_resource`` say, finds the slot
    open and shares it. FastMCP logs and swallows what a provider raises, so an error
    stored in the slot is raised again here, after the request is handled, in place of
    whatever the request made of its absence (an unknown skill, say).

    It is raised as an ``MCPError``, so both protocol eras answer alike (the legacy
    one would send code 0 and the error's text for anything else): an ``MCPError`` the
    pin raised goes through whole, and any other failure is ``-32603`` "Internal
    server error", the original logged once, at error, with its traceback.
    """

    def __init__(self, plugins: Plugins) -> None:
        self._plugins = plugins

    async def on_request(self, context: Any, call_next: Any) -> Any:
        return await _pinned_around(self._plugins, lambda: call_next(context))

    @staticmethod
    def _fail(error: Exception, owner: bool) -> NoReturn:
        """Fail the request for its pin's ``error``: raised as it is if an ``MCPError``,
        else as an internal error, the original logged here and nowhere else (the SDK
        logs only what it is not handed an ``MCPError`` for). Only the scope that opened
        the slot logs: one nested in it shares the slot and just raises."""
        if isinstance(error, MCPError):
            raise error
        if owner:
            log.error(
                "plugin pin failed: %s: %s", type(error).__name__, error, exc_info=error
            )
        raise MCPError(code=INTERNAL_ERROR, message="Internal server error") from error


async def _pinned_around(plugins: Plugins, call: Callable[[], Awaitable[_T]]) -> _T:
    """``call()`` inside the pin slot of ``plugins``: the open one, else one opened
    for it. It fails for the pin's error as ``_PinScope`` says, logged by the opener."""
    pins = _PINS.get() or {}
    slot = pins.get(plugins)
    token = None
    if slot is None:
        slot = _Slot()
        token = _PINS.set({**pins, plugins: slot})
    try:
        result = await call()
    except Exception:
        if slot.error is None:
            raise
        result = None  # the pin's failure is what the request fails with
    finally:
        if token is not None:
            _PINS.reset(token)
    if slot.error is not None:
        _PinScope._fail(slot.error, token is not None)
    return cast(_T, result)


@dataclass
class _Flight:
    """The one build being made for a key, which every reader of the key awaits."""

    done: anyio.Event
    build: _Build | None = None
    error: Exception | None = None


@dataclass
class _Memo:
    """The builds kept, least recently used first, and the ones being made."""

    builds: OrderedDict[_Key, _Build]
    flights: dict[_Key, _Flight]


def _owned(served: _Served) -> dict[str, str]:
    """What ``served`` serves, as the owners map names it: what -> its plugin. A
    file's address is keyed by its URI, as a skill's is (PLUG-66)."""
    name = served.plugin.name
    return {
        **dict.fromkeys(served.plugin.skills, name),
        **{f"prompt:{prompt}": name for prompt in served.plugin.prompts},
        **{file.uri: name for file in served.prompts},
        **{f"agent:{agent}": name for agent in served.plugin.agents},
        **{file.uri: name for file in served.agents},
        **{f"rule:{file.item.name}": name for file in served.rules},
        **{file.uri: name for file in served.rules},
    }


class _Named(NamedTuple):
    """A prompt or an agent file as its set names it: its ``uri`` and ``place`` follow
    ``name``, and ``clash`` is the plugin with its plain name when it is renamed."""

    file: _File
    name: str
    clash: str | None


def _decided(
    kind: str,
    said: str,
    files: Iterable[_File],
    owners: Mapping[str, str],
    read: Plugin,
    last: Plugin,
    skipped: list[tuple[str, str]],
) -> list[_Named]:
    """``files``, prompts or agents as ``kind`` says, named against a set's ``owners``
    (PLUG-88, PLUG-64), the ones it skips added to ``skipped``.

    A file keeps its read name when the set has none of it, else is served as
    ``<name>@<plugin>``, else is skipped, taken or not usable. Its address follows the
    name decided, its file's for its read name and ``<name>@<plugin>.md`` for a rename,
    and a file whose address the set or a file entered before it serves is skipped too,
    claiming no name (PLUG-66).
    """
    named: list[_Named] = []
    addresses: dict[str, str] = {}  # an entered file's URI -> its path
    for file in files:
        name = file.item.name
        clash = owners.get(f"{kind}:{name}")
        if clash is not None:
            name = f"{name}@{read.name}"
            reason = None
            if not _usable(read.name):
                reason = f"{kind} name {name!r} is not a usable name"
            elif (held := owners.get(f"{kind}:{name}")) is not None:
                reason = f"{kind} {name} is already served by plugin {held}"
            if reason is not None:
                _skip_file(read, last, skipped, said, file.path, reason)
                continue
            place = (f"{name}.md",)
            file = replace(
                file, uri=_file_uri(kind, read.namespace, place), place=place
            )
        # Its address, as its name gives it: another plugin's, or a file of this one
        # entered before it, named as a clash within one plugin is (PLUG-18, PLUG-66).
        if (holder := owners.get(file.uri)) is not None:
            reason = f"{file.uri} is already served by plugin {holder}"
            _skip_file(read, last, skipped, said, file.path, reason)
            continue
        if (first := addresses.get(file.uri)) is not None:
            reason = f"{file.uri} is already served by {first}"
            _skip_file(read, last, skipped, said, file.path, reason)
            continue
        addresses[file.uri] = file.path
        named.append(_Named(file, name, clash))
    return named


def _warn_renamed(kind: str, each: _Named, read: Plugin, last: tuple[str, ...]) -> None:
    """Warns that ``each`` is served renamed, unless ``last``, the names the plugin was
    last served with, has it so."""
    if each.clash is not None and each.name not in last:
        log.warning(
            f"{kind} %s is already served by plugin %s, so plugin %s serves it as %s",
            each.file.read_name,
            each.clash,
            read.name,
            each.name,
        )


def _enter(
    served: _Served, owners: Mapping[str, str], meta: AgentMeta | None
) -> _Served:
    """``served`` as it enters a set whose ``owners`` are given (PLUG-64, PLUG-88).

    Built from the plugin and its files as read, never as an earlier set served them,
    so each entry is decided afresh, in two passes. Names and addresses first
    (``_decided``): that gives the plugin as it enters. Then ``meta``, once per agent
    named, with that name and that plugin (PLUG-73): its keys are added to the agent's
    ``_meta``, and a raise skips the agent, so it claims no name.

    A rename's or a skip's warning is logged only when the plugin as last served did
    not have it, so re-entering does not warn again, and a rename's only once the
    file is served so; a bad result of ``meta`` is warned of on each entry. With
    nothing renamed, skipped or given keys this is the ``_Served`` read; with the
    outcome of the last entry, ``served`` itself, so a ``Plugin`` a server holds stays
    the one served.
    """
    read = served.read
    last = served.plugin
    skipped = list(read.skipped)
    asked = _decided(
        "prompt", "prompt", served.read_prompts, owners, read, last, skipped
    )
    prompts: list[_File] = []
    for each in asked:
        file = each.file
        if each.clash is not None:
            _warn_renamed("prompt", each, read, last.prompts)
            file = replace(
                file, item=_served_prompt(file.item, each.name, file.uri, file.text)
            )
        prompts.append(file)
    named = _decided(
        "agent", "agent file", served.read_agents, owners, read, last, skipped
    )

    # A rule's name, then its address: the first plugin in the set to serve either
    # keeps it, and the plugin is never refused for it (RUL-9).
    rules: list[_File] = []
    for file in served.read_rules:
        name = file.item.name
        # Either claim holds it: nested namespaces (``a``, ``a/b``) give one address two
        # names, as only a namespace's first segment goes into a name (PLUG-63).
        holder = owners.get(f"rule:{name}")
        if holder is not None:
            reason = f"rule {name} is already served by plugin {holder}"
        elif (holder := owners.get(file.uri)) is not None:
            reason = f"{file.uri} is already served by plugin {holder}"
        if holder is not None:
            _skip_file(read, last, skipped, "rule", file.path, reason)
            continue
        rules.append(file)
    rule_uris = _by_name(rules)
    prompt_names = tuple(file.item.name for file in prompts)

    entering = read
    changed = len(skipped) > len(read.skipped) or any(
        each.clash is not None for each in (*asked, *named)
    )
    if changed:
        entering = replace(
            read,
            prompts=prompt_names,
            agents=tuple(each.name for each in named),
            agent_files=tuple(_agent_file(each) for each in named),
            rules=rule_uris,
            skipped=tuple(skipped),
        )
    agents: list[_File] = []
    files: list[AgentFile] = []
    for each in named:
        file, name, clash = each
        keys: Mapping[str, object] = file.meta
        if meta is not None:
            try:
                keys = _agent_meta(meta, name, entering)
            except Exception as exc:  # noqa: BLE001 - a server's agent_meta fails one agent, never its plugin (PLUG-73)
                reason = str(exc) or type(exc).__name__
                failed = (file.path, f"agent_meta failed: {reason}")
                if failed not in last.skipped:
                    log.error(
                        "plugin %s: agent_meta failed on agent %s, so it is not "
                        "served: %s",
                        read.name,
                        name,
                        reason,
                    )
                skipped.append(failed)
                changed = True
                continue
        if keys:
            changed = True
        _warn_renamed("agent", each, read, last.agents)
        if clash is not None or keys:
            # A renamed file's uri and place were set with its name, above.
            agent = _addressed_agent(served_as(file.item, name, keys), file.uri)
            file = replace(file, item=agent, meta=keys)
        agents.append(file)
        files.append(_agent_file(each))

    if not changed:
        if last is read:
            return served
        return replace(
            served,
            plugin=read,
            prompts=served.read_prompts,
            agents=served.read_agents,
            rules=served.read_rules,
        )
    plugin = replace(
        read,
        prompts=prompt_names,
        agents=tuple(file.item.name for file in agents),
        agent_files=tuple(files),
        rules=rule_uris,
        skipped=tuple(skipped),
    )
    entered = replace(
        served, prompts=tuple(prompts), agents=tuple(agents), rules=tuple(rules)
    )
    if plugin == last:
        if (entered.prompts, entered.agents, entered.rules) == (
            served.prompts,
            served.agents,
            served.rules,
        ):
            return served
        # Only the agents' keys differ: the Plugin a server holds stays the one served.
        plugin = last
    return replace(entered, plugin=plugin)


def _agent_file(each: _Named) -> AgentFile:
    return AgentFile(each.name, each.file.path, renamed=each.clash is not None)


def _by_name(rules: Iterable[_File]) -> tuple[str, ...]:
    """The ``rule://`` URIs of ``rules``, in name order (RUL-12)."""
    return tuple(file.uri for file in sorted(rules, key=lambda f: f.item.name))


def _skip_file(
    read: Plugin,
    last: Plugin,
    skipped: list[tuple[str, str]],
    said: str,
    path: str,
    reason: str,
) -> None:
    """Adds the file at ``path``, a ``said``, to ``skipped``, warned of when the plugin
    as last served did not skip it so."""
    if (path, reason) not in last.skipped:
        # ``said`` is in the template, not an argument: a server's log filter tells
        # the kinds apart by the record's template.
        log.warning(f"plugin %s: {said} %s is skipped: %s", read.name, path, reason)
    skipped.append((path, reason))


def _agent_meta(fn: AgentMeta, name: str, plugin: Plugin) -> Mapping[str, object]:
    """The keys ``fn`` adds to agent ``name``'s ``_meta``, as their JSON round trip,
    so the server cannot change them later; empty for None (PLUG-73).

    The layer's own key is dropped, and a result that is not a dict, or does not
    survive JSON, is dropped whole, each with a warning. A raise is the caller's.
    """
    result = fn(name, plugin)
    if result is None:
        return MappingProxyType({})
    about = f"plugin {plugin.name}: agent_meta for agent {name}"
    if not isinstance(result, Mapping):
        log.warning(
            "%s returned %s, not a dict; it is dropped", about, type(result).__name__
        )
        return MappingProxyType({})
    keys = dict(result)
    if META_KEY in keys:
        log.warning(
            "%s returned %s, which is the layer's; it is dropped", about, META_KEY
        )
        del keys[META_KEY]
    if not _survives_json(keys):
        log.warning("%s is not representable as JSON; it is dropped", about)
        return MappingProxyType({})
    return MappingProxyType(json.loads(json.dumps(keys, allow_nan=False)))


class _Prefixed(Prompt):
    """A command that writes the prefix into what it renders (GW-7): its text is
    rewritten with the build, but an argument is given at the request, so the
    rendered text is written again. An address already prefixed is left alone.

    It wraps any ``Prompt`` a reader gives (PLUG-62), served as ``inner`` is, its own
    ``_render`` and ``convert_result`` included, and prefixes the text of each text
    message in the result. Other content passes as it is.
    """

    inner: Prompt
    prefix: str
    schemes: tuple[str, ...] = gateway.SCHEMES

    async def _render(self, arguments: dict[str, Any] | None = None) -> PromptResult:
        # FastMCP serves a prompt by its _render, so the inner prompt's own _render and
        # convert_result decide what is served, and only its texts are written here.
        result = await self.inner._render(arguments)
        if not result.messages:  # an InputRequiredPromptResult, say: nothing to write
            return result
        return result.model_copy(
            update={"messages": [self._message(m) for m in result.messages]}
        )

    def _message(self, message: Message) -> Message:
        content = message.content
        if not isinstance(content, TextContent):
            return message
        text = gateway._write(content.text, self.prefix, self.schemes)
        return message.model_copy(
            update={"content": content.model_copy(update={"text": text})}
        )


class _Rewrite:
    """One build's rewriting: ``chain`` run over what each admitted plugin serves.

    Each method gives what is served in place of one item, or None when the item
    fails (PLUG-59): it is logged at error and left out of the build.
    """

    def __init__(
        self, chain: tuple[Rewriter, ...], view: Hashable, admitted: tuple[Plugin, ...]
    ) -> None:
        self._chain = chain
        self._view = view
        self._admitted = admitted
        self._skills: dict[int, Mapping[str, str]] = {}  # one per plugin per build

    def _site(self, served: _Served, kind: Kind, path: str, uri: str) -> Site:
        folders = self._skills.get(id(served))
        if folders is None:
            folders = self._skills[id(served)] = MappingProxyType(
                {served.skill_dirs[k]: skills._root(k) for k in served.catalogue}
            )
        return Site(
            plugin=served.plugin,
            namespace=served.plugin.namespace,
            kind=kind,
            path=path,
            uri=uri,
            view=self._view,
            admitted=self._admitted,
            skills=folders,
        )

    def _failed(
        self, served: _Served, by: str | None, path: str, what: str, reason: str
    ) -> None:
        """Logs an item left out. ``by`` is the rewriter that failed it, None for a
        re-parse or a rename, which every rewriter in the chain may have caused."""
        log.error(
            "plugin %s: %s failed on %s, so %s is not served for view %r: %s",
            served.plugin.name,
            by or ", ".join(name_of(rewriter) for rewriter in self._chain),
            path,
            what,
            self._view,
            reason,
        )

    def _run(self, served: _Served, site: Site, text: str, what: str) -> str | None:
        try:
            return run(self._chain, site, text)
        except RewriteFailed as exc:
            self._failed(served, exc.rewriter, site.path, what, exc.reason)
            return None

    def skill(
        self, served: _Served, key: str, skill: skills.Skill
    ) -> skills.Skill | None:
        """The skill at ``key``, its text files rewritten: the one read when none
        changes, else rebuilt, failed when FastMCP refuses it or its name changes."""
        folder = served.skill_dirs[key]
        what = skills._file_uri(key, skills.ENTRY)
        files: dict[str, str | bytes] = dict(skill.files)
        changed = False
        for file, data in skill.files.items():
            text = text_of(file, data)
            if text is None:
                continue  # served as it is (PLUG-58)
            path = _joined(folder, file)
            site = self._site(served, "skill", path, skills._file_uri(key, file))
            new = self._run(served, site, text, what)
            if new is None:
                return None
            if new != text:
                files[file] = new
                changed = True
        if not changed:
            return skill
        entry = _joined(folder, skills.ENTRY)
        try:
            built = skills.Skill.from_files(files)
        except ValueError as exc:
            self._failed(served, None, entry, what, skills._reason(exc))
            return None
        if built.name != skill.name:
            reason = f"its name is now {built.name!r}, not {skill.name!r}"
            self._failed(served, None, entry, what, reason)
            return None
        return built

    def prompt(self, served: _Served, file: _File) -> tuple[Prompt, str | None] | None:
        """A command, rewritten, and its text when that changed (else None): the one
        served when its text is unchanged, else read again, under the name it was read
        with, by the reader it was read with (PLUG-62), and served under the name its
        set gave it (PLUG-88)."""
        item = file.item
        what = f"prompt {item.name}"
        site = self._site(served, "command", file.path, file.uri)
        new = self._run(served, site, file.text, what)
        if new is None:
            return None
        if new == file.text:
            return item, None
        prompt = _read_command(
            served.reader, new, file.path, file.read_name, served.plugin
        )
        if isinstance(prompt, str):
            self._failed(served, None, file.path, what, prompt)
            return None
        return _served_prompt(prompt, item.name, file.uri, new), new

    def agent(self, served: _Served, file: _File) -> tuple[Agent, str | None] | None:
        """An agent, rewritten, and its text when that changed (else None): the one
        served when its text is unchanged, else re-parsed and served under the name
        its set gave it (PLUG-64), failed when it no longer parses or is named
        otherwise than it was read."""
        item = file.item
        what = f"agent {item.name}"
        site = self._site(served, "agent", file.path, file.uri)
        new = self._run(served, site, file.text, what)
        if new is None:
            return None
        if new == file.text:
            return _linked(served, file, item, self._admitted), None
        agent = parse_agent(
            new, served.by_name, served.prefix, stem=file.stem, folders=file.folders
        )
        if isinstance(agent, str):
            self._failed(served, None, file.path, what, agent)
            return None
        if agent.name != file.read_name:
            reason = f"its name is now {agent.name!r}, not {file.read_name!r}"
            self._failed(served, None, file.path, what, reason)
            return None
        addressed = _addressed_agent(served_as(agent, item.name, file.meta), file.uri)
        return _linked(served, file, addressed, self._admitted), new

    def rule(self, served: _Served, file: _File) -> tuple[Rule, str | None] | None:
        """A rule, rewritten, and its text when that changed (else None): the one read
        when its text is unchanged, else re-parsed under its name, and failed when it no
        longer reads as a rule or its trigger is another (RUL-13)."""
        item = file.item
        what = f"rule {item.name}"
        site = self._site(served, "rule", file.path, file.uri)
        new = self._run(served, site, file.text, what)
        if new is None:
            return None
        if new == file.text:
            return item, None
        rule = parse_rule(new, item.name)
        if isinstance(rule, str):
            self._failed(served, None, file.path, what, rule)
            return None
        if rule.trigger != item.trigger:
            reason = f"its trigger is now {rule.trigger!r}, not {item.trigger!r}"
            self._failed(served, None, file.path, what, reason)
            return None
        return rule, new

    def file_indexes(
        self,
        folders: Mapping[str, tuple[dict, ...]],
        files: Mapping[str, _Material],
    ) -> dict[str, TextResource | None]:
        """Each prompt, agent and rule folder's ``_index.md`` and ``_index.json``,
        rendered from ``folders`` and rewritten; None for one that failed (PLUG-68).

        Its site is the first plugin of ``files`` with a file in the folder, at the
        folder's path in it: the file's folder, less one segment for each folder
        between the index's and the file where it was read. A renamed file's address
        is its name's, at the namespace's top (PLUG-66), but its file stays where it
        was read, so the segments are counted from its place as read.
        """
        first: dict[str, tuple[_Material, int]] = {}
        for material in files.values():
            for uri, depth in _folders_in(material)[2]:
                first.setdefault(uri, (material, depth))
        found: dict[str, TextResource | None] = {}
        for folder, children in folders.items():
            material, depth = first[folder]
            parts = PurePosixPath(material.file.path).parent.parts
            # The place as read ends in a suffix of the file's folder, and depth is
            # below its length, so this drops what is there and never more. A leading
            # part's site is its plugin's namespace folder (PLUG-80).
            below = len(_read_place(material)) - 1 - max(depth, 0)
            path = _joined(*parts[: len(parts) - below])
            for name in (skills.INDEX_MD, skills.INDEX_JSON):
                uri = f"{folder}/{name}"
                resource = skills._index_of(uri, list(children))
                site = self._site(material.served, "index", path, uri)
                new = self._run(material.served, site, resource.text, uri)
                found[uri] = (
                    None if new is None else resource.model_copy(update={"text": new})
                )
        return found

    async def indexes(
        self,
        served: _Served,
        key: str,
        skill: skills.Skill,
        provider: skills.SkillManifestProvider,
        owners: Mapping[str, Plugin],
    ) -> dict[str, TextResource | None]:
        """Each folder's ``_index.md`` and ``_index.json`` of ``skill``, at ``key``,
        both rendered from its folders' children, listed in one pass with ``provider``,
        and rewritten; None for one that failed. ``owners`` is the build's. The skill
        was trimmed of its reserved files when it was read, so it is not trimmed (or
        warned of) again."""
        found: dict[str, TextResource | None] = {}
        folders = await skills._skill_children(provider, key, skill)
        for rel in sorted(folders):
            children = _as_listed(folders[rel], owners)
            path = _joined(served.skill_dirs[key], rel)
            folder = skills._folder_uri(key, rel)
            for name in (skills.INDEX_MD, skills.INDEX_JSON):
                uri = f"{folder}/{name}"
                resource = skills._index_of(uri, children)
                site = self._site(served, "index", path, uri)
                new = self._run(served, site, resource.text, uri)
                found[uri] = (
                    None if new is None else resource.model_copy(update={"text": new})
                )
        return found


def _within(path: str, folder: str) -> bool:
    """Whether ``path`` is ``folder`` or lies below it, by whole ``/`` segments."""
    return path == folder or path.startswith(folder + "/")


def _nested(served: _Served, earlier: Iterable[_Served]) -> str | None:
    """Why ``served`` may not join a set holding ``earlier`` (PLUG-76), else None:
    its namespace inside a skill of an earlier plugin, or a skill of its holding an
    earlier plugin's namespace. Checked in ``earlier``'s order, the first direction
    before the second for each."""
    ns = served.plugin.namespace
    for other in earlier:
        for key in other.catalogue:
            if _within(ns, key):
                return (
                    f"namespace {ns} is inside skill {skills._root(key)} "
                    f"of plugin {other.plugin.name}"
                )
        theirs = other.plugin.namespace
        for key in served.catalogue:
            if _within(theirs, key):
                return (
                    f"skill {skills._root(key)} holds namespace {theirs} "
                    f"of plugin {other.plugin.name}"
                )
    return None


def _files_and_folders(served: _Served) -> tuple[set[str], dict[str, None]]:
    """The address of each prompt, agent and rule file ``served`` serves, and each
    folder they make, in file order (PLUG-79)."""
    files: set[str] = set()
    folders: dict[str, None] = {}
    namespace = served.plugin.namespace
    for file in (*served.prompts, *served.agents, *served.rules):
        files.add(file.uri)
        scheme = file.uri.partition("://")[0]
        for uri, _ in _folders_at(scheme, namespace, file.place):
            folders.setdefault(uri)
    return files, folders


def _clash(served: _Served, earlier: Iterable[_Served]) -> str | None:
    """Why ``served`` may not join a set holding ``earlier`` (PLUG-80), else None: a
    folder its files make at a file's address, or a file of its at a folder's, of an
    earlier plugin or its own. Checked in ``earlier``'s order, then against itself, the
    first direction before the second for each."""
    files, folders = _files_and_folders(served)
    for other in (*earlier, served):
        theirs, their_folders = (
            (files, folders) if other is served else _files_and_folders(other)
        )
        name = other.plugin.name
        for uri in folders:
            if uri in theirs:
                return f"folder {uri} is a file of plugin {name}"
        for uri in sorted(files):
            if uri in their_folders:
                return f"file {uri} is a folder of plugin {name}"
    return None


class PluginSet:
    """A set of plugins built apart from what is served, then served whole (PLUG-50).

    ``add`` reads and checks a plugin as ``add_plugin`` does and ``keep`` carries one
    the server serves now, unread. A clash is checked against the plugins in this set
    alone, so a set that leaves a plugin out may add another that serves the same
    thing. A skill URI served already refuses the plugin, and so does a namespace
    nesting with a skill (PLUG-76) or a file at a folder's address (PLUG-80). A prompt
    or an agent whose name is served is renamed or skipped instead, and one whose
    address is served skipped, decided as the plugin enters the set (PLUG-64, PLUG-66,
    PLUG-88), so each returns the plugin as it entered. A refused plugin raises and
    leaves the set unchanged. Nothing here is served until ``mcp.serve(set)``; the set
    is then a snapshot, and adding to it afterwards changes nothing served.
    """

    def __init__(self, plugins: Plugins) -> None:
        self._plugins = plugins
        self._served: list[_Served] = []
        self._owners: dict[str, str] = {}  # what is in the set -> the plugin serving it

    @property
    def plugins(self) -> tuple[Plugin, ...]:
        """The plugins in the set, in the order they were added to it."""
        return tuple(served.plugin for served in self._served)

    def add(
        self,
        address: str | os.PathLike[str],
        *,
        namespace: str | None = None,
        manifest: Mapping[str, object] | None = None,
    ) -> Plugin:
        """Reads and checks the plugin at ``address`` as ``add_plugin`` does (PLUG-2,
        PLUG-3) and adds it to the set. A refused plugin raises its ``PluginError``."""
        served = self._plugins._load(address, namespace, manifest, self._owners)
        try:
            entered = self._carry(served)
        except PluginError as exc:
            raise PluginError(
                f"plugin {served.plugin.address} is not served: {exc}"
            ) from None
        return entered.plugin

    def keep(self, plugin: Plugin) -> Plugin:
        """Carries a plugin the server serves now into the set, without reading it
        again, and returns it as it entered (PLUG-64, PLUG-88). A plugin not served now
        is a ``ValueError``; one that clashes with the set is a ``PluginError``."""
        for served in self._plugins.current:
            if served.plugin is plugin:
                break
        else:
            raise ValueError(
                f"plugin {plugin.name} is not served now: keep() carries a plugin "
                "this server serves"
            )
        try:
            entered = self._carry(served)
        except PluginError as exc:
            raise PluginError(f"plugin {plugin.address} is not served: {exc}") from None
        return entered.plugin

    def _carry(self, served: _Served) -> _Served:
        """Adds ``served`` to the set as it enters it, and returns that: refused whole
        when a skill of it is owned already, or when its namespace and a skill of the
        set nest (PLUG-76), its prompts and agents named and addressed by the set
        (PLUG-88, PLUG-64, PLUG-66), and refused when a file and a folder of it and the
        set, or of its own, share an address (PLUG-80)."""
        for uri in served.plugin.skills:
            if (owner := self._owners.get(uri)) is not None:
                raise PluginError(f"{uri} is already served by plugin {owner}")
        if (reason := _nested(served, self._served)) is not None:
            raise PluginError(reason)
        entered = _enter(served, self._owners, self._plugins._agent_meta)
        # Its files as they enter: one the set skips or renames makes no folder.
        if (reason := _clash(entered, self._served)) is not None:
            raise PluginError(reason)
        self._owners.update(_owned(entered))
        self._served.append(entered)
        return entered


class Plugins:
    """A server's plugins and loaders: what ``QuickMCP`` delegates to.

    Everything a plugin serves is read and checked against the set it joins before any
    of it is served, so a refused plugin leaves no trace. What is served is a
    ``_State``, replaced whole by ``serve`` and never changed in place. The server's
    one skills provider, prompts provider and agents extension read the request's pin
    instead (``pinned``): a build of what the view admits of the state served once the
    request's view has run.
    """

    def __init__(self, server: FastMCP, container: Any = None) -> None:
        self._server = server
        self._container = container
        self._loaders: dict[str, PluginLoader] = {}
        # Schemes whose loader a server may replace once: the built-in file (PLUG-61).
        self._replaceable: set[str] = {"file"}
        self._skills: _Skills | None = None
        self._prompts: _Prompts | None = None
        self._files: _Files | None = None
        self._agents: _Agents | None = None
        self._rules: _Rules | None = None
        self._tools: _ResourceTools | None = None
        self._pointer: BinaryPointer | None = None
        self._words = _Words()
        self._instructions: Callable[[Resolved], str | None] = lambda resolved: None
        self._state = _State(0, ())
        self._view: Callable[[], View | Awaitable[View]] | None = None
        self._rewriters: tuple[Rewriter, ...] = ()
        self._reader: CommandReader = read_command
        self._agent_meta: AgentMeta | None = None
        self._memo = _Memo(OrderedDict(), {})
        # Builds are made one at a time, in the order asked for (PLUG-55, #99).
        self._building = anyio.Lock()
        # The gateway targets already warned of as a plugin namespace (GW-16).
        self._shadowed: set[str] = set()
        self.add_loader(LocalLoader())
        self._replaceable = {"file"}

    @property
    def current(self) -> tuple[_Served, ...]:
        return self._state.current

    @property
    def generation(self) -> int:
        return self._state.generation

    @property
    def served(self) -> tuple[Plugin, ...]:
        return tuple(served.plugin for served in self.current)

    def add_loader(self, loader: PluginLoader) -> None:
        schemes = tuple(scheme.lower() for scheme in loader.schemes)
        if not schemes:
            raise ValueError(f"{type(loader).__name__} names no scheme")
        for scheme in schemes:
            if scheme in self._loaders and scheme not in self._replaceable:
                raise ValueError(f"a loader for {scheme}:// is already registered")
        for scheme in schemes:
            self._loaders[scheme] = loader
            self._replaceable.discard(scheme)

    def _loader_for(self, address: str) -> PluginLoader:
        match = _SCHEME.match(address)
        scheme = match.group(1).lower() if match else "file"
        loader = self._loaders.get(scheme)
        if loader is not None:
            return loader
        try:
            installed = LOADERS.for_url(f"{scheme}://")
        except LookupError as error:
            names = ", ".join(LOADERS.schemes) or "none"
            raise PluginError(
                f"no loader for {scheme}:// addresses: register one with "
                "mcp.add_loader() or install a distribution that registers one in "
                f"{LOADERS.name} (installed: {names})"
            ) from error
        loader = self._built(installed)
        if LOADERS.lifetime == "singleton":
            for listed in (scheme, *loader.schemes):
                self._loaders.setdefault(listed.lower(), loader)
        return loader

    def _built(self, cls: Any) -> PluginLoader:
        """A loader of the installed class, built as the container builds: by
        annotation, with the group's lifetime."""
        who = f"{LOADERS.name}: {getattr(cls, '__qualname__', repr(cls))!r}"
        by = LOADERS.registered_by(cls)
        try:
            if self._container is not None:
                loader = self._container.build_now(cls)
            else:
                loader = cls()
            _ = (loader.schemes, loader.materialise)  # a loader has both
        except Exception as exc:
            raise PluginError(
                f"{who} can't be built ({by}): {type(exc).__name__}: {exc}"
            ) from exc
        return loader

    def plugin_set(self) -> PluginSet:
        return PluginSet(self)

    def serve(self, staging: PluginSet) -> None:
        """Makes ``staging`` the served set, in one assignment (PLUG-51)."""
        if staging._plugins is not self:
            raise ValueError("this plugin set belongs to another server")
        served = tuple(staging._served)
        if served:
            try:
                self._check_first()
            except PluginError as exc:
                raise PluginError(f"the plugin set is not served: {exc}") from None
        self._providers(served)
        self._state = _State(self._state.generation + 1, served)
        self._memo = _Memo(OrderedDict(), {})  # last: no build of the old set is kept

    def check_own(self, uri: object) -> None:
        """Refuses ``uri`` for the server's own resource once it has a plugin, when it
        is under a reserved scheme (PLUG-72)."""
        if self._files is not None and _reserved(uri):
            raise ValueError(
                f"{uri}: {_RESERVED_TEXT} are reserved for the plugins in a server "
                "that has one"
            )

    def serve_tools(self) -> None:
        """Serves ``list_resources`` and ``read_resource``, and writes the prefix into
        what every tool sends, once: the first plugin brings them, and so does the
        first library (DLV-6, GW-10). The caller has refused the server's own tool of
        either name (``_check_first``, ``Libraries.add``)."""
        if self._tools is not None:
            return
        self._tools = _ResourceTools(
            lambda: self._pointer,
            lambda: self._words,
            lambda resolved: self._instructions(resolved),
        )
        self._server.add_provider(self._tools)
        self._server.add_middleware(gateway._WriteThePrefix(self._server))

    def check_own_tool(self, name: str | None) -> None:
        """Refuses ``name`` for the server's own tool once it has a plugin or a library,
        when the plugin layer serves a tool by that name itself (DLV-7)."""
        if self._tools is not None and name in TOOL_NAMES:
            raise ValueError(
                f"{name}: {_serves_itself(name)}, so the server's own is refused "
                "(DLV-7)"
            )

    def _check_first(self) -> None:
        """Refuses the server's first plugin when the server has its own resource
        under a reserved scheme (PLUG-72), or its own tool by a name the plugin layer
        serves (DLV-7). Once it has a plugin, ``check_own`` and ``check_own_tool``
        keep it from getting one."""
        if self._files is not None:
            return
        uri = _own_reserved(self._server)
        if uri is not None:
            raise PluginError(
                f"the server has its own resource at {uri}, and {_RESERVED_TEXT} are "
                "the plugins'"
            )
        name = _own_tool(self._server)
        if name is not None:
            raise PluginError(
                f"the server has its own tool {name}, but {_serves_itself(name)}: "
                f"remove the server's {name} (DLV-7)"
            )

    def set_binary_pointer(self, fn: BinaryPointer) -> None:
        """Makes ``fn`` what ``read_resource`` asks where a binary's link is listed
        (DLV-6), in place of any earlier one."""
        self._pointer = fn

    def set_tool_words(self, words: _Words) -> None:
        """Makes ``words`` what the resource tools say they are for (DLV-25), in place
        of any earlier ones."""
        self._words = words

    def set_instructions(self, fn: Callable[[Resolved], str | None]) -> None:
        """Makes ``fn`` what ``read_resource`` asks for the server's instructions for a
        client that shows its model none (DLV-26), in place of any earlier one."""
        self._instructions = fn

    def set_view(self, fn: Callable[[], View | Awaitable[View]]) -> None:
        """Makes ``fn`` the view, called once per request and awaited when it returns
        an awaitable (PLUG-53)."""
        self._view = fn
        self._memo = _Memo(OrderedDict(), {})  # last: no build of the old view is kept

    def add_rewriter(self, fn: Rewriter) -> None:
        """Adds ``fn`` to the end of the rewriters, run by every build (PLUG-56)."""
        self._rewriters = (*self._rewriters, fn)
        self._memo = _Memo(OrderedDict(), {})  # last: no build without it is kept

    def set_command_reader(self, fn: CommandReader) -> None:
        """Makes ``fn`` the reader of every plugin read from now on (PLUG-62). A
        plugin read already keeps the reader it was read with, so no build changes."""
        self._reader = fn

    def set_agent_meta(self, fn: AgentMeta) -> None:
        """Makes ``fn`` the ``agent_meta`` of every plugin entering a set from now on
        (PLUG-73), in place of any earlier one. It runs on set entry, never in a
        build, so the plugins served keep their keys, and no build changes, until
        they next enter a set."""
        self._agent_meta = fn

    def _chain(self, key: _Key) -> tuple[Rewriter, ...]:
        """The rewriters a build for ``key`` runs, in order: the one place the order
        is decided. Empty means no rewriting, and no copies.

        A prefix (GW-5) is written by one last rewriter, after the server's own, so
        none of them sees the prefix and none can undo it.
        """
        prefix = self._prefix_of(key)
        if prefix is None:
            return self._rewriters
        schemes = self._schemes_in(key)

        def write(site: Site, text: str) -> str:
            return gateway._write(text, prefix, schemes)

        write.__name__ = write.__qualname__ = "gateway prefix (GW-5)"  # PLUG-59's log
        return (*self._rewriters, write)

    def _key(self, state: _State, view: View, prefix: str | None) -> _Key:
        """The build key of ``view`` over ``state`` and the request's ``prefix``: the
        one place a key is made. No prefix is None, so a server behind no gateway
        keeps the one build it always had (GW-6). A prefixed key of a server with
        libraries holds the schemes it serves as a fourth part, so a library added
        later is written into the next build; with none the key is as it always was,
        and a plain build is never touched. An opened bundle route's view part is
        marked: a rewriter may read a caller the view's key does not tell, so a build
        made for one is never that route's, nor the other way round (BND-17)."""
        seen = (_NOBODY, view.key) if _KNOWS_NOBODY.get() else view.key
        schemes = gateway._schemes_of(self._server)
        if prefix is None or schemes == gateway.SCHEMES:
            return (state.generation, seen, prefix)
        return (state.generation, seen, prefix, schemes)

    @staticmethod
    def _schemes_in(key: _Key) -> tuple[str, ...]:
        """The schemes part of a key ``_key`` made; a key of three parts, a prefixed
        one built by hand, has the plugins' alone."""
        if len(key) < 4:
            return gateway.SCHEMES
        schemes = key[3]
        assert isinstance(schemes, tuple)
        return schemes

    @staticmethod
    def _prefix_of(key: _Key) -> str | None:
        """The prefix part of a key ``_key`` made: the one place it is read back."""
        prefix = key[2]
        assert prefix is None or isinstance(prefix, str)
        return prefix

    async def pinned(self) -> _Pin:
        """The request's pin, made by its first reader; off a request, a fresh one.

        A failure to pin is stored in the request's slot and raised to every reader,
        and ``_PinScope`` fails the request with it.
        """
        slot = (_PINS.get() or {}).get(self)
        if slot is None:
            return await self._pin()
        while slot.pin is None and slot.error is None:
            if slot.done is None:
                done = slot.done = anyio.Event()
                try:
                    slot.pin = await self._pin()
                except Exception as exc:  # noqa: BLE001 - any failure to pin must fail the request (PLUG-53), not be swallowed by FastMCP
                    slot.error = exc
                finally:
                    if slot.pin is None and slot.error is None:
                        slot.done = None  # cancelled: the next reader pins afresh
                    done.set()
            else:
                await slot.done.wait()
        if slot.error is not None:
            raise slot.error
        return slot.pin

    def _read_labels(self, uri: str) -> _ReadLabels | None:
        """The labels of a read of ``uri``, from the build the request already pinned.

        It never pins: a read that pinned no build (none served, one answered without a
        provider, one that failed to pin) is not the layer's, and gives None.
        """
        slot = (_PINS.get() or {}).get(self)
        pin = None if slot is None else slot.pin
        return None if pin is None or not self.current else _labels(pin.build, uri)

    async def _pin(self) -> _Pin:
        """One pin, made fresh. The view runs first, so a set it serves (PLUG-51) is
        what the request reads. The memo and the state are taken after it and before
        any await, and a build is stored only while its memo is still the server's, so
        a change made during a build is never stored where a later request finds it. A
        view may serve; nothing else. An async view's set is read after it returns,
        like a sync one's."""
        view = await self._call_view()
        return await self._pin_view(view)

    async def _call_view(self) -> View:
        """The one place a view is called. An awaitable result is awaited in the
        caller's task, never in a thread, and a view replaced during that await is
        called in its place."""
        while True:
            fn = self._view
            if fn is None:
                return _EVERY
            view = fn()
            if not inspect.isawaitable(view):
                return view  # a sync view: today's path exactly
            view = await view
            if self._view is fn:
                return view
            # plugin_view landed while it awaited: the new view answers (new memo)

    async def _pin_view(self, view: View) -> _Pin:
        """The pin for ``view``: the memo and the state are taken, then the key, then
        the build."""
        memo = self._memo
        state = self._state
        key = self._key(state, view, gateway.prefix())
        build = await self._build_for(memo, state, view, key)
        return _Pin(state, view, key, build)

    async def _quiet_pin(self) -> _Pin | None:
        """The request's pin for a reader that must not fail it, or None.

        The slot's pin when it holds one, and None when it holds an error, which fails
        the request anyway. Otherwise a pin made outside the slot, through the same
        build cache the request's readers share, so the first reader later finds the
        build kept; its failure is never stored there, only logged once per view and
        error (the handshake has no session, so that is across the server).
        """
        slot = (_PINS.get() or {}).get(self)
        if slot is not None and slot.pin is not None:
            return slot.pin
        if slot is not None and slot.error is not None:
            return None
        key = None
        try:
            view = await self._call_view()
            key = view.key
            return await self._pin_view(view)
        except Exception as exc:  # noqa: BLE001 - a count must never fail the handshake
            detail = f"{type(exc).__name__}: {exc}"
            if _warn_once(f"skill count {key!r}", detail):
                log.error(
                    "skill count skipped for view %r: %s: %s; "
                    "the instructions get no count",
                    key,
                    type(exc).__name__,
                    exc,
                )
            return None

    async def skill_count(self) -> SkillCount | None:
        """How many skills the mode's listing holds and how many the cap cuts, for the
        request's handshake, or None when it cannot be told (DLV-11, DLV-17). It reads
        the cached build and the request's manifests, and runs no listing. Under
        ``local``, and under ``mcp`` without ``skills`` in ``X-MCP-Listed``, it counts
        no plugin skill, so it pins no build."""
        own = await skills._own_count(self._server, self._skills)
        resolved = _resolved()
        via, listed = resolved.via, resolved.listed
        if self._skills is None:
            return _count(own, 0, resolved.max, via, listed) if own else None
        if via == "local" or (via == "mcp" and "skills" not in listed):
            return _count(own, 0, resolved.max, via, listed)
        pin = await self._quiet_pin()
        if pin is None:
            return None
        return _count(own, len(pin.build.entries), resolved.max, via, listed)

    async def _build_for(
        self, memo: _Memo, state: _State, view: View, key: _Key
    ) -> _Build:
        """The build for ``key``: kept, in flight, or made now and kept while ``memo``
        is still the server's."""
        if key in memo.builds:
            memo.builds.move_to_end(key)
            return memo.builds[key]
        flight = memo.flights.get(key)
        if flight is not None:
            with self._span(state, key, "waited"):
                await flight.done.wait()
            if flight.error is not None:
                raise flight.error
            if flight.build is None:  # its maker was cancelled: make it again
                return await self._build_for(memo, state, view, key)
            return flight.build
        flight = memo.flights[key] = _Flight(anyio.Event())
        try:
            # The span covers the wait for the lock: a trace shows each request's wait.
            with self._span(state, key, "made") as span:
                try:
                    # Only a rewritten build yields, so only it takes the lock; one
                    # that does not is never queued behind it. Taken once the flight
                    # is registered, so a second reader of the key waits on the
                    # flight, not here. The lock is not reentrant: _make never pins.
                    async with self._building if self._chain(key) else nullcontext():
                        build = flight.build = await self._make(state, view, key)
                except Exception:
                    raise
                except BaseException:
                    span.set_attribute("kubed.build.outcome", "cancelled")
                    raise
                span.set_attributes(
                    {
                        "kubed.build.skills": len(build.catalogue),
                        "kubed.build.prompts": len(build.prompts),
                        "kubed.build.agents": len(build.agents),
                    }
                )
        except Exception as exc:
            flight.error = exc  # every reader awaiting the flight raises it too
            raise
        finally:
            del memo.flights[key]
            flight.done.set()
        if memo is self._memo:
            memo.builds[key] = flight.build
            while len(memo.builds) > BUILDS:
                # A prefixed build goes first, so a client naming prefixes never
                # pushes out a build with none (GW-6).
                drop = next(
                    (k for k in memo.builds if self._prefix_of(k) is not None), None
                )
                if drop is None:
                    memo.builds.popitem(last=False)
                else:
                    del memo.builds[drop]
        return flight.build

    def _span(
        self, state: _State, key: _Key, outcome: str
    ) -> AbstractContextManager[trace.Span]:
        """The span of a build made or waited on for ``key`` (TEL-24); a kept build has
        none, as it is every request's."""
        return _TRACER.start_as_current_span(
            "kubed.mcp.build",
            attributes={
                "kubed.build.generation": state.generation,
                "kubed.build.prefixed": self._prefix_of(key) is not None,
                "kubed.build.outcome": outcome,
            },
        )

    def _warn_if_shadowed(self, prefix: str, state: _State) -> None:
        """Warn, once per target for the server's life, when ``prefix``'s target is the
        first segment of a plugin namespace in ``state``, any view's (GW-16): its
        ``skill://<target>/`` addresses read as the target's (GW-13), never the
        namespace's. Synchronous, so the check and the add are one step on the loop."""
        target = prefix[:-1]
        if target in self._shadowed or not any(
            s.plugin.namespace.partition("/")[0] == target for s in state.current
        ):
            return
        self._shadowed.add(target)
        log.warning(
            "gateway target '%s' is also a plugin namespace: its skill://%s/ "
            "addresses cannot be told from the gateway's form, so serve this server "
            "under another target",
            target,
            target,
        )

    async def _make(self, state: _State, view: View, key: _Key) -> _Build:
        """A build of what ``view`` admits of ``state``, from what was read: it never
        reads the disk. With no rewriter it serves the objects read; with any, the
        rewritten text, and each folder's indexes, rendered now. Either way it holds
        each prompt, agent and rule file and their folders (PLUG-66, PLUG-68), and
        each agent's skills are resolved among the plugins it admits (PLUG-33)."""
        chain = self._chain(key)
        prefix = self._prefix_of(key)
        if prefix is not None:
            self._warn_if_shadowed(prefix, state)
        admitted = tuple(s for s in state.current if view.admits(s.plugin))
        plugins = tuple(s.plugin for s in admitted)
        if not chain:
            read = [
                _material(s, f, _linked(s, f, f.item, plugins), _as_served(f, None))
                for s in admitted
                for f in (*s.prompts, *s.agents, *s.rules)
            ]
            plain = MappingProxyType(
                {k: skill for s in admitted for k, skill in s.catalogue.items()}
            )
            owners = _owners(admitted, plain, read)
            return _Build(
                admitted=plugins,
                catalogue=plain,
                prompts=tuple(f.item for s in admitted for f in s.prompts),
                agents=tuple(m.item for m in read if isinstance(m.item, Agent)),
                rewritten=False,
                indexes=MappingProxyType({}),
                files=MappingProxyType({m.file.uri: m for m in read}),
                folders=MappingProxyType(_folder_rows(read)),
                entries=self._rows(plain, owners),
                owners=owners,
                rules=_rule_entries(read),
            )
        rewrite = _Rewrite(chain, view.key, plugins)
        catalogue: dict[str, skills.Skill] = {}
        prompts: list[Prompt] = []
        agents: list[Agent] = []
        materials: list[_Material] = []
        # A rewritten build is the slow one (#99): it yields to the loop after each
        # item, so other requests, health checks included, are answered meanwhile.
        for served in admitted:
            for k, skill in served.catalogue.items():
                if (built := rewrite.skill(served, k, skill)) is not None:
                    catalogue[k] = built
                await anyio.lowlevel.checkpoint()
            for file in served.prompts:
                rewritten = rewrite.prompt(served, file)
                await anyio.lowlevel.checkpoint()
                if rewritten is None:
                    continue
                prompt, text = rewritten
                prompts.append(
                    prompt
                    if prefix is None
                    else _Prefixed(
                        **{f: getattr(prompt, f) for f in Prompt.model_fields},
                        inner=prompt,
                        prefix=prefix,
                        schemes=self._schemes_in(key),
                    )
                )
                materials.append(
                    _material(served, file, prompt, _as_served(file, text))
                )
            for file in served.agents:
                rewritten = rewrite.agent(served, file)
                await anyio.lowlevel.checkpoint()
                if rewritten is None:
                    continue
                agent, text = rewritten
                agents.append(agent)
                materials.append(_material(served, file, agent, _as_served(file, text)))
            for file in served.rules:
                rewritten = rewrite.rule(served, file)
                await anyio.lowlevel.checkpoint()
                if rewritten is None:
                    continue
                rule, text = rewritten
                materials.append(_material(served, file, rule, _as_served(file, text)))
        files = {m.file.uri: m for m in materials}
        folders = _folder_rows(materials)
        owners = _owners(admitted, catalogue, materials)
        indexes: dict[str, TextResource | None] = {}
        for served in admitted:
            for k in served.catalogue:
                if k in catalogue:
                    # Set whenever a plugin serves a skill (_providers).
                    assert self._skills is not None
                    indexes |= await rewrite.indexes(
                        served, k, catalogue[k], self._skills, owners
                    )
                    await anyio.lowlevel.checkpoint()
        indexes |= rewrite.file_indexes(folders, files)
        return _Build(
            admitted=plugins,
            catalogue=MappingProxyType(catalogue),
            prompts=tuple(prompts),
            agents=tuple(agents),
            rewritten=True,
            indexes=MappingProxyType(indexes),
            files=MappingProxyType(files),
            folders=MappingProxyType(folders),
            entries=self._rows(catalogue, owners),
            owners=owners,
            rules=_rule_entries(materials),
        )

    def _rows(
        self, catalogue: Mapping[str, skills.Skill], owners: Mapping[str, Plugin]
    ) -> tuple[skills.SkillFileResource, ...]:
        """Each skill's ``SKILL.md`` row, made from the build's own catalogue, rewritten
        or not, with the server's one skills provider, its ``_meta`` naming the plugin
        ``owners`` gives for it (PLUG-86). Without a provider there is no skill to
        list."""
        if self._skills is None:
            return ()
        return tuple(
            row.model_copy(update={"meta": _named(row.meta, row.uri, owners)})
            for row in skills._entries(self._skills, skills._manifests(catalogue))
        )

    def add(
        self,
        address: str | os.PathLike[str],
        namespace: str | None = None,
        manifest: Mapping[str, object] | None = None,
    ) -> Plugin:
        """A new set of the served plugins and the new one, served (PLUG-52)."""
        staging = self.plugin_set()
        for served in self.current:
            staging._carry(served)
        plugin = staging.add(address, namespace=namespace, manifest=manifest)
        self.serve(staging)
        return plugin

    def _load(
        self,
        address: str | os.PathLike[str],
        namespace: str | None,
        manifest: Mapping[str, object] | None,
        owners: dict[str, str],
    ) -> _Served:
        address = os.fspath(address)
        prefix = _namespace(namespace, self._server.name)
        try:
            self._check_first()
            loader = self._loader_for(address)
            try:
                root = loader.materialise(address)
            except PluginError:
                raise
            except (OSError, ValueError) as exc:
                raise PluginError(str(exc) or type(exc).__name__) from exc
            plugin = read_plugin(root, manifest)
            notes = list(plugin.components.notes)
            reader = self._reader
            read = self._read(
                replace(plugin, address=address, namespace=prefix),
                prefix,
                notes,
                owners,
                reader,
            )
        except PluginError as exc:
            raise PluginError(f"plugin {address} is not served: {exc}") from None
        for note in dict.fromkeys(notes):
            log.warning("plugin %s: %s", plugin.name, note)
        plugin = replace(
            plugin,
            address=address,
            namespace=prefix,
            components=replace(plugin.components, notes=tuple(notes)),
            skills=tuple(
                f"skill://{quote(key, safe='/')}/{skills.ENTRY}"
                for key in read.catalogue
            ),
            prompts=tuple(file.item.name for file in read.prompts),
            agents=tuple(file.item.name for file in read.agents),
            skipped=tuple(read.skipped),
            agent_files=tuple(AgentFile(f.item.name, f.path) for f in read.agents),
            rules=_by_name(read.rules),
        )
        prompts = tuple(read.prompts)
        agents = tuple(read.agents)
        rules = tuple(read.rules)
        return _Served(
            plugin=plugin,
            catalogue=dict(read.catalogue),
            skill_dirs=dict(read.skill_dirs),
            prompts=prompts,
            agents=agents,
            by_name=dict(read.by_name),
            prefix=read.prefix,
            reader=reader,
            read=plugin,
            read_prompts=prompts,
            read_agents=agents,
            rules=rules,
            read_rules=rules,
        )

    def _claim(
        self,
        claims: Sequence[tuple[str, str]],
        plugin: Plugin,
        seen: dict[str, Path],
        path: Path,
        skip: _Skip,
        owners: Mapping[str, str],
        *,
        files: bool = True,
    ) -> bool:
        """Whether every ``(key, what)`` of ``claims`` is free, recording them all
        only then, so a file skipped for one never holds another. The first held
        decides: refused when served, skipped when this plugin has it already, the
        warning naming both files when ``files``."""
        for key, what in claims:
            owner = owners.get(key)
            if owner is not None:
                raise PluginError(f"{what} is already served by plugin {owner}")
            if key in seen:
                first = seen[key]
                if files:
                    log.warning(
                        "%s is already served by %s; %s is skipped", what, first, path
                    )
                else:
                    log.warning(
                        "plugin %s: %s is skipped, served already", plugin.name, what
                    )
                skip(path, f"{what} is already served by {skip.relative(first)}")
                return False
        for key, _ in claims:
            seen[key] = path
        return True

    def _read(
        self,
        plugin: Plugin,
        prefix: str,
        notes: list[str],
        owners: Mapping[str, str],
        reader: CommandReader,
    ) -> _Read:
        base = plugin.root.resolve()
        parts = plugin.components
        seen: dict[str, Path] = {}
        skip = _Skip(base)

        catalogue: dict[str, skills.Skill] = {}
        skill_dirs: dict[str, str] = {}
        by_name: dict[str, str] = {}
        for folder in parts.skills:
            for path, location in _skill_folders(base, folder, notes):
                key = f"{prefix}/{path}"
                uri = f"skill://{quote(key, safe='/')}/{skills.ENTRY}"
                if not self._claim(
                    ((uri, uri),), plugin, seen, location, skip, owners, files=False
                ):
                    continue
                skill = skills._load_skill(location)
                where = location.relative_to(base).as_posix()
                where = "" if where == "." else where
                if not isinstance(skill, str):
                    skill = _with_includes(plugin, base, where, skill)
                if isinstance(skill, str):
                    skip(location, skill)
                    continue
                catalogue[key] = skill
                skill_dirs[key] = where
                by_name.setdefault(skill.name, uri)
        # The server is already a scope for prompts, agents and rules: only an explicit
        # namespace other than its own is a prefix, and only its first segment
        # (PLUG-63).
        own = prefix == self._server.name
        named = "" if own else prefix.split("/")[0] + "_"
        prompts: list[_File] = []
        for path, folders_in, place in _md_files(
            base, "commands", parts.commands, notes
        ):
            uri = _file_uri("prompt", prefix, place)
            if reason := _at_index(place, uri):
                log.warning("prompt %s is skipped: %s", path, reason)
                skip(path, reason)
                continue
            # Copilot's .prompt.md is the file type: x.prompt.md is x (PLUG-62).
            segments = (*folders_in, path.stem.removesuffix(".prompt"))
            name = named + "_".join(segments)
            if not all(_usable(part) for part in (*segments, name)):
                reason = f"prompt name {name!r} is not a usable name"
                log.warning("prompt %s is skipped: %s", path, reason)
                skip(path, reason)
                continue
            try:
                data = path.read_bytes()
                text = _decoded(data)
            except (OSError, UnicodeDecodeError) as exc:
                log.warning("prompt %s is skipped: %s", path, exc)
                skip(path, str(exc))
                continue
            inlined = _inlined(plugin, base, skip.relative(path), text, None)
            if inlined != text:
                text, data = inlined, inlined.encode("utf-8")
            prompt = _read_command(reader, text, skip.relative(path), name, plugin)
            if isinstance(prompt, str):
                log.warning("prompt %s is skipped: %s", path, prompt)
                skip(path, prompt)
                continue
            # The name first, so a file both clash on is skipped for it. Across plugins,
            # the set names and addresses prompts (PLUG-88).
            claims = ((f"prompt:{prompt.name}", f"prompt {prompt.name}"), (uri, uri))
            if self._claim(claims, plugin, seen, path, skip, {}):
                prompts.append(
                    _File(
                        path=skip.relative(path),
                        uri=uri,
                        data=data,
                        text=text,
                        item=_addressed_prompt(prompt, uri, text),
                        stem=path.stem,
                        folders=tuple(folders_in),
                        place=place,
                        read_name=prompt.name,
                    )
                )

        agents: list[_File] = []
        for path, segments, place in _md_files(base, "agents", parts.agents, notes):
            uri = _file_uri("agent", prefix, place)
            if reason := _at_index(place, uri):
                log.warning("agent file %s is skipped: %s", path, reason)
                skip(path, reason)
                continue
            try:
                data = path.read_bytes()
                text = _decoded(data)
            except (OSError, UnicodeDecodeError) as exc:
                log.warning("agent file %s is skipped: %s", path, exc)
                skip(path, str(exc))
                continue
            agent = parse_agent(text, by_name, named, stem=path.stem, folders=segments)
            if isinstance(agent, str):
                log.warning("agent file %s is skipped: %s", path, agent)
                skip(path, agent)
            elif self._claim(
                ((f"agent:{agent.name}", f"agent {agent.name}"), (uri, uri)),
                plugin,
                seen,
                path,
                skip,
                {},  # across plugins, the set names and addresses agents (PLUG-64)
            ):
                agents.append(
                    _File(
                        path=skip.relative(path),
                        uri=uri,
                        data=data,
                        text=text,
                        item=_addressed_agent(agent, uri),
                        stem=path.stem,
                        folders=tuple(segments),
                        place=place,
                        read_name=agent.name,
                    )
                )
        rules: list[_File] = []
        for path, segments, place in _rule_files(base, notes) if parts.rules else ():
            uri = _file_uri("rule", prefix, place)
            if reason := _at_index(place, uri):
                log.warning("rule %s is skipped: %s", path, reason)
                skip(path, reason)
                continue
            names = (*segments, path.stem)
            name = named + "_".join(names)
            if not all(_usable(part) for part in (*names, name)):
                reason = f"rule name {name!r} is not a usable name"
                log.warning("rule %s is skipped: %s", path, reason)
                skip(path, reason)
                continue
            try:
                data = path.read_bytes()
                text = _decoded(data)
            except (OSError, UnicodeDecodeError) as exc:
                log.warning("rule %s is skipped: %s", path, exc)
                skip(path, str(exc))
                continue
            rule = parse_rule(text, name)
            if isinstance(rule, str):
                log.warning("rule %s is skipped: %s", path, rule)
                skip(path, rule)
            elif self._claim(
                ((f"rule:{name}", f"rule {name}"), (uri, uri)),
                plugin,
                seen,
                path,
                skip,
                {},  # across plugins, the set names and addresses rules (RUL-9)
            ):
                rules.append(
                    _File(
                        path=skip.relative(path),
                        uri=uri,
                        data=data,
                        text=text,
                        item=rule,
                        stem=path.stem,
                        folders=tuple(segments),
                        place=place,
                    )
                )
        return _Read(
            catalogue, skill_dirs, prompts, agents, by_name, named, skip.skipped, rules
        )

    def _providers(self, served: tuple[_Served, ...]) -> None:
        # The first plugin with a skill brings the Skills extension (PLUG-20), the
        # first plugin the prompts provider, the files provider (PLUG-66), the agents
        # extension (PLUG-27), which binds resources/directory/read, ReadTheIndex
        # (PLUG-68), the resource tools (DLV-6), and the rules extension (RUL-15).
        if self._skills is None and any(each.catalogue for each in served):
            self._skills = _Skills(self)
            skills.serve(self._server, self._skills)
        if not served:
            return
        if self._prompts is None:
            self._prompts = _Prompts(self)
            self._server.add_provider(self._prompts)
        if self._files is None:
            self._files = _Files(self)
            self._server.add_provider(self._files)
        self.serve_tools()
        if self._agents is None:
            self._agents = _Agents(self)
            self._server.add_extension(self._agents)
            self._server.add_middleware(
                AdvertiseLegacyExtensions({EXTENSION_ID: SETTINGS})
            )
            skills._read_the_index(self._server)
        # Its own guard: the rules extension does not depend on the agents one.
        if self._rules is None:
            self._rules = _Rules(self)
            self._server.add_extension(self._rules)
            self._server.add_middleware(
                AdvertiseLegacyExtensions({RULES_ID: self._rules.settings()})
            )
