"""Rewriters: what a server does to the text it serves, when a build is made.

A rewriter is ``fn(site, text) -> str``. It is shown each text file a build serves,
with the ``Site`` that says where the file is and who it is served to, and returns the
text to serve in its place. ``run`` applies a chain of them in order; one that raises
or returns anything but a ``str`` is a ``RewriteFailed`` naming it, and fails only the
item it was rewriting (PLUG-59).
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from urllib.parse import unquote

if TYPE_CHECKING:
    from .plugins import Plugin

Kind = Literal["skill", "command", "agent", "rule", "index"]


@dataclass(frozen=True)
class Site:
    """Where a text file is served, and to whom (PLUG-57).

    ``path`` is the file's path in ``plugin``, root-relative; for an index, its
    folder's. ``uri`` is the address it is served at; for an index, the index's own.
    ``view`` is the view's key, ``admitted`` the plugins it admits, in the order
    served. ``skills`` maps each skill folder ``plugin`` serves, root-relative (``""``
    for the root), to the folder's ``skill://`` URI; one build shares it, read-only.
    """

    plugin: Plugin
    namespace: str
    kind: Kind
    path: str
    uri: str
    view: Hashable
    admitted: tuple[Plugin, ...]
    skills: Mapping[str, str]


Rewriter = Callable[[Site, str], str]


class RewriteFailed(ValueError):
    """A rewriter that raised or returned anything but a ``str``, and why."""

    def __init__(self, rewriter: str, reason: str) -> None:
        super().__init__(f"{rewriter}: {reason}")
        self.rewriter = rewriter
        self.reason = reason


def name_of(rewriter: Rewriter) -> str:
    """How a log names ``rewriter``: its ``__qualname__``, else its ``repr``."""
    return getattr(rewriter, "__qualname__", None) or repr(rewriter)


def run(rewriters: Sequence[Rewriter], site: Site, text: str) -> str:
    """``text`` after each of ``rewriters``, in order."""
    for rewriter in rewriters:
        try:
            result = rewriter(site, text)
        except Exception as exc:
            # Blind on purpose: a server's rewriter may raise anything, and PLUG-59
            # fails only its item. Re-raised, so ruff's BLE001 does not apply.
            reason = str(exc) or type(exc).__name__
            raise RewriteFailed(name_of(rewriter), reason) from exc
        if not isinstance(result, str):
            reason = f"returned {type(result).__name__}, not str"
            raise RewriteFailed(name_of(rewriter), reason)
        text = result
    return text


# A qualified name, ``<plugin>:<skill>``, after kb's ``catalogue/names.py``: not inside
# a path, a URL, a placeholder or a longer word, and not a file (``kit:writing.md``).
# ``/<path>`` after it is a file of that skill: no segment starts with a dot, so the
# path stays inside the skill, and a sentence's closing ``.`` is not part of it.
_QUALIFIED = re.compile(
    r"(?<![\w./:@+~%{$#-])(?P<slash>/)?(?P<plugin>[\w-]+(?:\.[\w-]+)*):(?P<skill>[\w-]+)"
    r"(?P<path>(?:/[\w~%+@-]+(?:\.[\w~%+@-]+)*)+)?"
    r"(?![\w:/~%+@-])(?!\.[\w.~%+@-])"
)
# What may not follow a folder in a path, so ``writing`` does not match ``writing.md``.
_BOUNDARY = r"(?![\w~%+@-])(?!\.[\w.~%+@-])"
_ROOT = "${CLAUDE_PLUGIN_ROOT}"
_SKILL_DIR = "${CLAUDE_SKILL_DIR}"
_ENTRY = "/SKILL.md"


def _qualified(site: Site, match: re.Match[str]) -> str:
    if match["slash"]:
        return match[0]  # a command: stays as written
    uri = _entry(site.admitted, match["plugin"], match["skill"])
    if uri is None:
        return match[0]
    return uri[: -len(_ENTRY)] + match["path"] if match["path"] else uri


def _entry(admitted: Sequence[Plugin], name: str, skill: str) -> str | None:
    """The ``SKILL.md`` URI of ``skill`` in the first of ``admitted`` whose manifest
    name is ``name`` and that serves it, or None (PLUG-33, PLUG-60)."""
    for plugin in admitted:
        if plugin.name != name:
            continue
        for uri in plugin.skills:
            folder = uri[: -len(_ENTRY)] if uri.endswith(_ENTRY) else None
            if folder is not None and unquote(folder.rsplit("/", 1)[-1]) == skill:
                return uri
    return None


def qualified_skill(admitted: Sequence[Plugin], name: str) -> str | None:
    """The ``SKILL.md`` URI a qualified name, ``<plugin>:<skill>``, names among
    ``admitted``, as ``to_mcp_form`` resolves it in text; None for any other name,
    a deep one, ``<plugin>:<skill>/<path>``, included, or one that names nothing
    served."""
    match = _QUALIFIED.fullmatch(name)
    if match is None or match["slash"] or match["path"]:
        return None
    return _entry(admitted, match["plugin"], match["skill"])


def to_mcp_form(site: Site, text: str) -> str:
    """``text`` with a plugin's local forms written as the addresses it is served at
    (PLUG-60): a qualified name of an admitted plugin's skill, with a path to one of
    its files or without, ``${CLAUDE_PLUGIN_ROOT}`` at or below a skill folder, and
    ``${CLAUDE_SKILL_DIR}`` inside a skill. What names nothing served stays as
    written."""
    text = _QUALIFIED.sub(lambda match: _qualified(site, match), text)
    pattern = _folders(tuple(site.skills))
    if pattern is not None:
        text = pattern.sub(lambda match: site.skills[match[1]], text)
    if "" in site.skills:
        text = re.sub(re.escape(_ROOT) + "(?=/)", lambda _: site.skills[""], text)
    if site.kind == "skill":
        own = _own(site.path, site.skills)
        if own is not None:
            text = text.replace(_SKILL_DIR, site.skills[own])
    return text


@functools.lru_cache(maxsize=64)
def _folders(keys: tuple[str, ...]) -> re.Pattern[str] | None:
    """``${CLAUDE_PLUGIN_ROOT}/<folder>`` for any of the skill folders ``keys``, the
    deepest tried first, so it wins; None when there is none but the root. Made once
    per plugin's folders, not per file: a build shows it every text file it serves."""
    folders = sorted((key for key in keys if key), key=len, reverse=True)
    if not folders:
        return None
    alternation = "|".join(re.escape(key) for key in folders)
    return re.compile(re.escape(_ROOT) + "/(" + alternation + ")" + _BOUNDARY)


def _own(path: str, folders: Mapping[str, str]) -> str | None:
    """The deepest of ``folders`` that ``path`` is inside, the root ``""`` last."""
    parent = path
    while parent:
        parent = parent.rpartition("/")[0]
        if parent in folders:
            return parent
    return None
