"""The resource library interface: a class that serves a URI scheme (RES-2, RES-3).

A ``Library`` subclass names a ``scheme`` and decorates methods with ``collection``,
``item`` and ``special``. Each decorator records one node on its function; ``describe``
collects a class's nodes, checks them and caches the result. A library imports nothing
from FastMCP, only this module. This module imports no FastMCP.
"""

from __future__ import annotations

import inspect
import json
import math
import re
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from itertools import count
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from .entrypoints import Group

if TYPE_CHECKING:
    from mcp_types import Annotations, Implementation, ResourceLink, TextContent

    from .delivery import Resolved

__all__ = [
    "RESERVED_SCHEMES",
    "Caller",
    "Entry",
    "Library",
    "LibraryError",
    "NotFound",
    "collection",
    "duration",
    "item",
    "libraries_group",
    "resource_link",
    "special",
]

# The gateway's schemes (gateway.SCHEMES, pinned by a test) plus ui, which is MCP Apps'.
RESERVED_SCHEMES = ("skill", "prompt", "agent", "rule", "ui")
_OWNERS = {"ui": "MCP Apps: ui:// is for a host to draw"}  # the rest: the plugins
_PLUGINS = "the plugins: skill://, prompt://, agent:// and rule:// are theirs"

_SCHEME = re.compile(r"[a-z][a-z0-9.-]*")
_VARIABLE = re.compile(r"\{(\+?)([A-Za-z_][A-Za-z0-9_]*)\}")
_KUBED_NAMES = ("_index.md", "_index.json", "_manifest")
_ORDER = count()


class LibraryError(ValueError):
    """A library that can't be added: ``library <who> is not added: <reason>``."""


class NotFound(LookupError):
    """Raised by a hook for a URI it has nothing at; returning None says the same.

    ``NotFound("reason")`` carries its reason into the miss the client reads (RES-24):
    write it for the caller, who reads it.
    """

    @property
    def reason(self) -> str | None:
        """The text the miss carries, or None for a ``NotFound`` with none."""
        return str(self) or None


@dataclass(frozen=True)
class Entry:
    """One line of a collection: ``path`` is relative to the scheme (``tasks/abc``).

    ``meta`` is the row's ``_meta`` in ``_index.json`` and ``resources/directory/read``,
    never in ``_index.md`` (RES-22): JSON, each key ``<reverse-domain>/<name>`` in the
    library's own namespace, such as ``com.example.notes/pinned``.
    """

    path: str
    name: str | None = None
    description: str | None = None
    mime_type: str | None = None
    meta: Mapping[str, Any] | None = field(default=None, hash=False)

    def __post_init__(self) -> None:
        path = self.path
        if not path:
            reason = "a path is not empty"
        elif (
            "://" in path or path.startswith("/") or path.endswith("/") or "//" in path
        ):
            reason = (
                "a path is relative to the scheme: no scheme, no leading or "
                "trailing slash, no empty segment"
            )
        elif (last := path.rsplit("/", 1)[-1]) in _KUBED_NAMES:
            reason = f"{last!r} is kubed-mcp's own name (RES-8)"
        else:
            if not self.meta:
                object.__setattr__(self, "meta", None)
            else:
                _check_meta(path, self.meta)
            return
        raise ValueError(f"Entry path {path!r}: {reason}")


# A _meta key as MCP spells one, with a prefix of two labels or more: a reverse domain.
_LABEL = r"[A-Za-z](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_META_KEY = re.compile(
    rf"(?P<prefix>{_LABEL}(?:\.{_LABEL})+)/[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
)
_MCP_LABELS = ("modelcontextprotocol", "mcp")
_KUBED_PREFIX = "io.kubed"


def _check_meta(path: str, meta: object) -> None:
    """A ``ValueError`` unless ``meta`` is a JSON object whose keys are each in a
    namespace of the library's own (RES-22)."""

    def refuse(reason: str) -> ValueError:
        return ValueError(f"Entry {path!r} meta: {reason}")

    if not isinstance(meta, Mapping):
        raise refuse(f"a meta is a dict, not {type(meta).__name__}")
    for key in meta:
        found = _META_KEY.fullmatch(key) if isinstance(key, str) else None
        if found is None:
            raise refuse(
                f"key {key!r} is not '<reverse-domain>/<name>', such as "
                "'com.example.notes/pinned': a key is in the library's own namespace"
            )
        labels = found["prefix"].lower().split(".")
        if labels == _KUBED_PREFIX.split("."):
            raise refuse(f"key {key!r}: {_KUBED_PREFIX}/ is kubed-mcp's own")
        if any(label in _MCP_LABELS for label in labels):
            raise refuse(f"key {key!r}: {found['prefix']}/ is MCP's")
    try:
        json.dumps(dict(meta), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise refuse(f"it is not JSON: {exc}") from None


def _empty() -> Mapping[str, tuple[str, ...]]:
    return MappingProxyType({})


@dataclass(frozen=True)
class Caller:
    """The request a hook runs for: what was resolved, and the raw query and headers.

    ``query`` and ``headers`` are empty off HTTP, and header names are lowercased. A
    server's ``header_prefix`` aliases are not applied: a library names its own headers.
    """

    delivery: Resolved
    query: Mapping[str, tuple[str, ...]] = field(default_factory=_empty)
    headers: Mapping[str, tuple[str, ...]] = field(default_factory=_empty)
    client_info: Implementation | None = None

    @property
    def prefix(self) -> str | None:
        """The gateway prefix the request names (GW-2)."""
        return self.delivery.prefix


@dataclass(frozen=True)
class _Spec:
    kind: Literal["collection", "item", "special"]
    path: str
    name: str | None
    description: str | None
    mime_type: str | None
    variables: tuple[str, ...]
    order: int
    listed: bool = True
    waits: str | None = None


@dataclass(frozen=True)
class Node:
    """One declared node of a library, in declaration order.

    ``waits`` is the method an item's read waits on, None for a node that never waits.
    """

    kind: Literal["collection", "item", "special"]
    path: str
    attr: str
    name: str
    description: str | None
    mime_type: str | None
    variables: tuple[str, ...]
    order: int
    listed: bool = True
    waits: str | None = None


@dataclass(frozen=True)
class Shape:
    """A library class described: its scheme, its nodes and its longest wait."""

    scheme: str
    nodes: tuple[Node, ...]
    wait_cap: float = 30

    def members(self, collection: Node) -> tuple[Node, ...]:
        """The nodes that belong to ``collection``, in declaration order: those under
        its path whose nearest collection it is, compared segment by segment as
        written (``{name}`` equals only ``{name}``)."""
        return tuple(
            node
            for node in self.nodes
            if node is not collection and self._nearest(node) is collection
        )

    def _nearest(self, node: Node) -> Node | None:
        """The collection whose path is the longest proper prefix of ``node``'s."""
        segments = node.path.split("/")
        best: Node | None = None
        depth = 0
        for each in self.nodes:
            above = each.path.split("/")
            if (
                each.kind == "collection"
                and each is not node
                and depth < len(above) < len(segments)
                and segments[: len(above)] == above
            ):
                best, depth = each, len(above)
        return best


def _fail(path: str, reason: str) -> LibraryError:
    return LibraryError(f"{path!r}: {reason}")


def _variables(kind: str, path: str) -> tuple[str, ...]:
    """The path's variable names, or a ``LibraryError`` for a path that isn't one."""
    if not path:
        raise _fail(path, "a path is not empty")
    if "://" in path or path.startswith("/") or path.endswith("/") or "//" in path:
        raise _fail(
            path,
            "a path is segments joined by single slashes: no scheme, no leading "
            "or trailing slash, no empty segment",
        )
    if "?" in path or "#" in path:
        raise _fail(path, "a path has no query or fragment")
    names: list[str] = []
    segments = path.split("/")
    last = segments[-1]
    if last in _KUBED_NAMES:
        raise _fail(path, f"{last!r} is kubed-mcp's own name (RES-8), not a node")
    for segment in segments:
        if "{" in segment or "}" in segment:
            found = _VARIABLE.fullmatch(segment)
            if found is None:
                raise _fail(
                    path,
                    f"{segment!r} is not template syntax: a segment is a literal, "
                    "{name} or {+name}",
                )
            if found.group(2) in names:
                raise _fail(path, f"the variable {found.group(2)!r} is used twice")
            names.append(found.group(2))
        elif segment.startswith("_") and kind != "special":
            raise _fail(
                path,
                f"{segment!r} starts with _, which only a special may: "
                "a name starting with _ is a special",
            )
    if kind == "special" and not last.startswith("_"):
        raise _fail(path, f"a special's last segment starts with _, not {last!r}")
    return tuple(names)


def _decorator(
    kind: Literal["collection", "item", "special"],
    path: str,
    name: str | None,
    description: str | None,
    mime_type: str | None,
    listed: bool = True,
    waits: str | None = None,
) -> Callable[[Callable], Callable]:
    variables = _variables(kind, path)
    spec = _Spec(
        kind,
        path,
        name,
        description,
        mime_type,
        variables,
        next(_ORDER),
        listed,
        waits,
    )

    def mark(fn: Callable) -> Callable:
        fn.__kubed_node__ = spec  # type: ignore[attr-defined]
        return fn

    return mark


def collection(
    path: str, *, name: str | None = None, description: str | None = None
) -> Callable[[Callable], Callable]:
    """The method lists the entries under ``path``: ``(self, caller, **vars)``."""
    return _decorator("collection", path, name, description, None)


def item(
    template: str,
    *,
    name: str | None = None,
    description: str | None = None,
    mime_type: str | None = None,
    waits: str | None = None,
) -> Callable[[Callable], Callable]:
    """The method reads one item at ``template``: ``(self, caller, **vars)``.

    ``waits`` names the method a ``?wait=`` read waits on (RES-16), of the same shape:
    it returns None when the value is not about to change, else an awaitable that ends
    when it has. An ``async`` one is awaited once for that value. A coroutine is run
    for the read and cancelled when the wait ends; a Future or Task the library
    returns is only no longer waited on, never cancelled, so readers may share one.
    """
    return _decorator("item", template, name, description, mime_type, waits=waits)


def special(
    path: str,
    *,
    name: str | None = None,
    description: str | None = None,
    mime_type: str | None = None,
    listed: bool = True,
) -> Callable[[Callable], Callable]:
    """The method reads a ``_``-named resource at ``path``: ``(self, caller, ...)``.

    ``listed=False``: no index lists it; it reads by its exact address (RES-10).
    """
    return _decorator("special", path, name, description, mime_type, listed)


class Library:
    """Base of a resource library: set ``scheme`` and decorate methods.

    ``wait_cap`` is the longest a ``?wait=`` read waits, in seconds (RES-17).

    A collection hook's entries are a folder's rows (``resources/directory/read``) and
    its templates' completions, and neither passes ``on_read_resource`` middleware. A
    library that must scrub or refuse them does it in the hook, or the server does it
    in ``on_request``, added before the first library (RES-26).
    """

    scheme: ClassVar[str]
    wait_cap: ClassVar[float] = 30


_cache: weakref.WeakKeyDictionary[type, Shape] = weakref.WeakKeyDictionary()


def _who(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def _scheme(cls: type) -> str:
    who = _who(cls)

    def refuse(reason: str) -> LibraryError:
        return LibraryError(f"library {who} is not added: {reason}")

    scheme = getattr(cls, "scheme", None)
    if scheme is None:
        raise refuse("it declares no scheme")
    if not isinstance(scheme, str) or not _SCHEME.fullmatch(scheme):
        raise refuse(
            f'scheme {scheme!r} is not a lowercase RFC 3986 scheme without "+": '
            'a letter, then letters, digits, "." or "-"'
        )
    if scheme in RESERVED_SCHEMES:
        raise refuse(f"scheme {scheme!r} belongs to {_OWNERS.get(scheme, _PLUGINS)}")
    return scheme


def _check_hook(cls: type, attr: str, spec: _Spec) -> None:
    fn = inspect.getattr_static(cls, attr)
    names = [
        p.name
        for p in inspect.signature(fn).parameters.values()
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
    ]
    wanted = list(spec.variables)
    has_caller = len(names) >= 2 and names[1] == "caller"
    if not has_caller or names[2:] != wanted:
        raise LibraryError(
            f"library {_who(cls)} is not added: {spec.path!r} on {attr} has the "
            f"variables {wanted} and the hook takes {names[1:]}: the hook is "
            f"(self, caller{''.join(', ' + v for v in wanted)})"
        )


def _check_waits(cls: type, spec: _Spec) -> None:
    if spec.waits is None:
        return
    if not inspect.isfunction(inspect.getattr_static(cls, spec.waits, None)):
        raise LibraryError(
            f"library {_who(cls)} is not added: {spec.path!r} waits on "
            f"{spec.waits!r}, which is no method of the library"
        )
    _check_hook(cls, spec.waits, spec)


def _wait_cap(cls: type) -> float:
    cap = getattr(cls, "wait_cap", None)
    if (
        isinstance(cap, bool)
        or not isinstance(cap, int | float)
        or not math.isfinite(cap)
        or cap <= 0
    ):
        raise LibraryError(
            f"library {_who(cls)} is not added: wait_cap is a number of seconds "
            f"above 0, not {cap!r}"
        )
    return cap


# ASCII digits only, and at most 10 of them, as DLV-4 bounds max (Python's \d and int()
# take any script's digits, and int() refuses past 4300 of them).
_DURATION = re.compile(r"([0-9]{1,10})(ms|s|m)?")


def duration(value: str) -> float | None:
    """The seconds ``value`` names, ``0.0`` for no wait; None for anything that is not a
    whole number then ``ms``, ``s`` or ``m``, or a bare whole number of seconds.

    RES-17's grammar, the one a library read parses ``?wait=`` with, public for a
    server's own route that takes ``?wait=`` too (RES-27)."""
    found = _DURATION.fullmatch(value)
    if found is None:
        return None
    number, unit = int(found[1]), found[2]
    if unit == "ms":
        return number / 1000
    return float(number * 60 if unit == "m" else number)


def _shape_of(path: str) -> str:
    return _VARIABLE.sub("{}", path)


def describe(cls: type[Library]) -> Shape:
    """The class's scheme and nodes in declaration order, checked; cached per class."""
    cached = _cache.get(cls)
    if cached is not None:
        return cached
    scheme = _scheme(cls)
    wait_cap = _wait_cap(cls)
    found: list[tuple[str, _Spec]] = []
    for attr in dir(cls):
        spec = getattr(inspect.getattr_static(cls, attr), "__kubed_node__", None)
        if isinstance(spec, _Spec):
            found.append((attr, spec))
    found.sort(key=lambda pair: pair[1].order)
    shapes: dict[str, str] = {}
    nodes: list[Node] = []
    for attr, spec in found:
        _check_hook(cls, attr, spec)
        _check_waits(cls, spec)
        shape = _shape_of(spec.path)
        if shape in shapes:
            raise LibraryError(
                f"library {_who(cls)} is not added: {shapes[shape]!r} and "
                f"{spec.path!r} are of one shape, and only one may be declared"
            )
        shapes[shape] = spec.path
        nodes.append(
            Node(
                spec.kind,
                spec.path,
                attr,
                spec.name or attr,
                spec.description,
                spec.mime_type,
                spec.variables,
                spec.order,
                spec.listed,
                spec.waits,
            )
        )
    result = Shape(scheme, tuple(nodes), wait_cap)
    _cache[cls] = result
    return result


def libraries_group(name: str) -> Group | None:
    """The entry-point group of one server's libraries, or None for a name with none.

    ``Notes`` is ``resources.notes.kubed.io``; each server is its own project, so
    one environment holding two servers never loads one's libraries into the other.
    """
    project = re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-.")
    if not project:
        return None
    return Group(f"resources.{project}.kubed.io", base=Library, name_attr="scheme")


def resource_link(
    uri: str,
    *,
    name: str | None = None,
    title: str | None = None,
    description: str | None = None,
    mime_type: str | None = None,
    annotations: Annotations | Mapping[str, Any] | None = None,
) -> list[ResourceLink | TextContent]:
    """A tool result that links to ``uri``: a ``ResourceLink`` and its address as text.

    Behind a gateway the address is written in the request's prefix, for every scheme
    the server serves, so the link routes back (RES-11); an address already written is
    left as it is. Off a request it is ``uri``. ``name`` is the plain address less its
    scheme. The text is the address, then ``: <description>`` when there is one, its
    whitespace made single spaces. Return it from a tool, or add it to a longer result.
    """
    # Imported here: this module imports no server library (FAC-11).
    import mcp_types

    from . import gateway

    prefix = gateway.prefix()
    written = gateway.prefixed(uri, prefix)
    if name is None:
        plain = gateway.unprefixed(written, prefix)
        name = plain.split("://", 1)[-1]
    if isinstance(annotations, Mapping):
        annotations = mcp_types.Annotations.model_validate(dict(annotations))
    link = mcp_types.ResourceLink(
        name=name,
        title=title,
        uri=written,
        description=description,
        mime_type=mime_type,
        annotations=annotations,
    )
    text = written
    if description:
        text += ": " + " ".join(description.split())
    return [link, mcp_types.TextContent(type="text", text=text)]
