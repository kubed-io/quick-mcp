"""The registry of a server's resource libraries (RES-4, RES-5, RES-6)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import weakref
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import mcp_types
from fastmcp.resources import Resource, ResourceContent, ResourceResult
from fastmcp.resources.template import ResourceTemplate, match_uri_template
from fastmcp.server.completions import normalize_completion
from fastmcp.server.extensions import ServerExtension
from fastmcp.server.middleware import Middleware
from fastmcp.server.providers import Provider
from fastmcp.utilities.versions import VersionSpec
from mcp_types import INTERNAL_ERROR
from pydantic import PrivateAttr

from mcp.shared.exceptions import MCPError

from ._wait import WAIT_SOURCE, duration, unshared, until, wait_value
from .container import SINGLETON, Recipe
from .delivery import _client_info, _resolved
from .gateway import _schemes_of, _take, _write
from .plugins import _own_resource, _own_tool, _serves_itself
from .protocol import AdvertiseLegacyExtensions
from .request import _warn_once, request_values
from .resources import (
    _KUBED_NAMES,
    _VARIABLE,
    Caller,
    Entry,
    Library,
    LibraryError,
    NotFound,
    describe,
    libraries_group,
)
from .resources import Node as _Node
from .skills import (
    DIRECTORY_READ,
    INDEX_JSON,
    INDEX_MD,
    INODE_DIRECTORY,
    _index_of,
    _Miss,
    _name_the_index,
    _served_children,
    _wire,
    _with_directory_read,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fastmcp import FastMCP
    from fastmcp.server.extensions import MethodBinding

    from ._shutdown import _Stop
    from .container import Container
    from .entrypoints import Group
    from .plugins import Plugins

# The seam #179 reads: a server's libraries, keyed by the server. The key is weak, but
# its value holds the container, which reaches the server, so today the entry lives as
# long as the server does. Nothing outside tests reads it until #179.
_LIBRARIES: weakref.WeakKeyDictionary[FastMCP, Libraries] = weakref.WeakKeyDictionary()

_ADDED = "add_library"

# The extension a server's first library brings, so a library's folders answer
# resources/directory/read with no plugin (RES-8). It is not FastMCP's Skills extension.
FOLDERS_ID = "io.kubed/resources"

log = logging.getLogger("kubed.mcp.resources")


# The reason a read of a library address with a query misses (RES-25).
NO_QUERY = "a library address takes no query"


def _internal_error() -> MCPError:
    """What a client reads when a hook raised: never the hook's own text (RES-8)."""
    return MCPError(code=INTERNAL_ERROR, message="Internal server error")


class _Complete(Middleware):
    """Answers a completion of a library template's values (RES-12).

    FastMCP has one completion handler per server, and it only knows the server's own
    prompts and templates, so a library reference is answered here, before it, with the
    request's caller. Any other reference goes on as sent.
    """

    def __init__(self, libraries: Libraries) -> None:
        # Weak: Libraries holds its server, which holds this middleware.
        self._libraries = weakref.ref(libraries)

    async def on_request(self, context: Any, call_next: Any) -> Any:
        message = context.message
        libraries = self._libraries()
        if (
            context.method != "completion/complete"
            or libraries is None
            or not isinstance(message, Mapping)
        ):
            return await call_next(context)
        ref = message.get("ref")
        argument = message.get("argument")
        if (
            not isinstance(ref, Mapping)
            or ref.get("type") != "ref/resource"
            or not isinstance(ref.get("uri"), str)
            or not isinstance(argument, Mapping)
        ):
            return await call_next(context)
        uri = _take(ref["uri"], _resolved().prefix, tuple(sorted(libraries.schemes)))
        given = message.get("context")
        arguments = given.get("arguments") if isinstance(given, Mapping) else None
        scheme = _scheme_of(uri)
        if scheme is not None and scheme in libraries.schemes:
            # What the listing hides, completion hides (as FastMCP's own handler does).
            target = await context.fastmcp_context.fastmcp._completion_target(
                "ref/resource", _lowered(uri)
            )
            if target is None:
                return _completed([])
        values = await libraries.complete(
            uri,
            str(argument.get("name", "")),
            str(argument.get("value", "")),
            arguments if isinstance(arguments, Mapping) else {},
        )
        if values is None:
            return await call_next(context)
        return _completed(values)


def _completed(values: list[str]) -> dict:
    """The completion as the dict the SDK's runner hands back for FastMCP's own, so an
    outer ``AuthMiddleware`` can empty it."""
    return mcp_types.CompleteResult(completion=normalize_completion(values)).model_dump(
        by_alias=True, mode="json", exclude_none=True
    )


def _lowered(uri: str) -> str:
    """``uri`` stripped, with its scheme in lowercase as the listing spells it."""
    uri = uri.strip()
    scheme = _scheme_of(uri)
    return uri if scheme is None else scheme + uri[len(scheme) :]


def _no_completion(ref: Any, argument: Any, context: Any) -> None:
    """The handler a server with none gets, so ``completion/complete`` is bound and
    declared: it answers nothing, and the server's own replaces it."""
    return


def _scheme_of(uri: object) -> str | None:
    """The scheme of a URI or a URI template, lowercase and stripped as the plugin
    layer compares them, or None for anything but a string with one."""
    if not isinstance(uri, str):
        return None
    scheme, sep, _ = uri.strip().partition("://")
    return scheme.lower() if sep else None


def _caller() -> Caller:
    """The caller of the current read: what the request resolved, its query and its
    headers (empty off HTTP), and the session's clientInfo."""
    values = request_values()
    query, headers = values if values is not None else ({}, {})

    def frozen(each: dict[str, list[str]]) -> MappingProxyType:
        return MappingProxyType({k: tuple(v) for k, v in each.items()})

    return Caller(_resolved(), frozen(query), frozen(headers), _client_info(None))


def _who(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


@dataclass(frozen=True)
class Folder:
    """What is in a collection's folder: ``rows`` are resources (wire dicts), and
    ``templates`` are the item addresses it keeps, which an index names and a
    directory read does not."""

    rows: list[dict]
    templates: list[dict]


@dataclass(frozen=True)
class Listing:
    """What a server's libraries show in ``resources/list`` and
    ``resources/templates/list``, made from their declarations alone (RES-9)."""

    resources: tuple[mcp_types.Resource, ...]
    templates: tuple[mcp_types.ResourceTemplate, ...]


def _listed_mime(node: _Node) -> str | None:
    """The media type a node is listed with: a folder for a collection, else the type
    it declares, which is absent when it declares none."""
    return INODE_DIRECTORY if node.kind == "collection" else node.mime_type


class Libraries:
    """What a server's libraries are: added, checked and recorded. It serves no read."""

    def __init__(
        self,
        server: FastMCP,
        container: Container,
        plugins: Plugins,
        name: str,
        stop: _Stop | None = None,
    ) -> None:
        # Weak: the registry is keyed by the server, and a value that held it would
        # keep its own key alive.
        self._server = weakref.ref(server)
        # The server's stop, which ends every wait (RES-21); None when nothing stops it.
        self._stop = stop
        self._container = container
        self._plugins = weakref.ref(plugins)
        self.group: Group | None = libraries_group(name)
        self._added: dict[
            type[Library], tuple[str, str]
        ] = {}  # cls -> (scheme, source)
        self._serving = False

    @property
    def classes(self) -> tuple[type[Library], ...]:
        return tuple(self._added)

    @property
    def schemes(self) -> frozenset[str]:
        return frozenset(scheme for scheme, _ in self._added.values())

    def add(self, library: Library) -> Library:
        """Records ``library``, an instance, and has the container give it back."""
        if not isinstance(library, Library):
            got = (
                f"the class {library.__name__}"
                if isinstance(library, type)
                else type(library).__name__
            )
            tail = (
                ": a class is registered by an entry point"
                if isinstance(library, type)
                else ""
            )
            raise TypeError(
                f"add_library takes an instance of a Library subclass, got {got}{tail}"
            )
        self._register(type(library), _ADDED, library)
        return library

    def load_installed(self) -> None:
        """Registers what the server's group names: the classes are imported now, and
        each is built by the container on its first read, never here."""
        if self.group is None:
            return
        for name in self.group.names:
            cls = self.group.get(name)
            dist = self.group.registered_by(cls).removeprefix("registered by ")
            self._register(cls, dist)

    def _register(
        self, cls: type[Library], source: str, instance: Library | None = None
    ) -> None:
        """Every check, then the record: a refused library leaves nothing."""
        scheme = describe(cls).scheme
        for other, (taken, how) in self._added.items():
            if taken == scheme:
                by = "" if how == _ADDED else f" (registered by {how})"
                raise LibraryError(
                    f"library {_who(cls)} is not added: {scheme}:// is already "
                    f"served by library {_who(other)}{by}"
                )
        server = self._server()
        assert server is not None
        own = _own_resource(
            server,
            lambda uri: _scheme_of(uri) == scheme,
            f"the library's {scheme}:// scheme",
        )
        if own is not None:
            raise LibraryError(
                f"library {_who(cls)} is not added: the server has its own resource "
                f"at {own}, and {scheme}:// is the library's"
            )
        name = _own_tool(server)
        if name is not None:
            raise LibraryError(
                f"library {_who(cls)} is not added: the server has its own tool "
                f"{name}, but {_serves_itself(name)}: remove the server's {name} "
                "(DLV-7)"
            )
        if not self._serving:
            # Before the record: a library whose folders cannot be bound is refused
            # whole, as the checks above refuse it.
            try:
                self._bind_folders(server, cls)
            except ValueError as exc:
                raise LibraryError(
                    f"library {_who(cls)} is not added: {DIRECTORY_READ} cannot be "
                    f"bound: {exc}"
                ) from exc
        self._added[cls] = (scheme, source)
        if instance is not None:
            self._container.provide(cls, instance)
        else:
            self._container.register(cls, Recipe(cls, SINGLETON))
        if not self._serving:
            self._serving = True
            server.add_provider(LibraryProvider(self))
            plugins = self._plugins()
            assert plugins is not None
            plugins.serve_tools()
            server.add_middleware(_Complete(self))
            if server._completion_handler is None:
                server.add_completion_handler(_no_completion)

    def _bind_folders(self, server: FastMCP, cls: type[Library]) -> None:
        """Bind ``resources/directory/read`` and name the index of a folder's miss,
        with the first library (Decided 7). FastMCP refuses an extension once serving
        has started: the library is served all the same, and the method stays as it
        was."""
        try:
            server.add_extension(_LibraryFolders())
        except RuntimeError:
            if not any(DIRECTORY_READ in b for b in server._extension_methods.values()):
                log.warning(
                    "resources/directory/read is not bound for library %s: "
                    "it was added after serving started",
                    _who(cls),
                )
        else:
            server.add_middleware(
                AdvertiseLegacyExtensions({FOLDERS_ID: {"directoryRead": True}})
            )
        _name_the_index(server)

    def listing(self) -> Listing:
        """The rows of every library, in the order added and then declared: each
        listed node with no variable, a collection, a special or a fixed item (Decided
        1); and the template of each listed node with a variable, spelled as FastMCP
        spells it (Decided 2). A waiting item's template ends in ``{?wait}``, and a
        fixed waiting item has that template beside its row (RES-17). No hook runs, and
        the request's delivery inputs change nothing here."""
        resources: list[mcp_types.Resource] = []
        templates: list[mcp_types.ResourceTemplate] = []
        for cls, (scheme, _) in self._added.items():
            for node in describe(cls).nodes:
                if not node.listed:
                    continue
                if node.variables or node.waits:
                    templates.append(
                        mcp_types.ResourceTemplate(
                            uriTemplate=_listed_template(scheme, node),
                            name=node.name,
                            description=node.description,
                            mimeType=_listed_mime(node),
                        )
                    )
                if node.variables:
                    continue
                resources.append(
                    mcp_types.Resource(
                        uri=f"{scheme}://{node.path}",
                        name=node.name,
                        description=node.description,
                        mimeType=_listed_mime(node),
                    )
                )
        return Listing(tuple(resources), tuple(templates))

    async def complete(
        self, uri: str, argument: str, value: str, context: Mapping[str, str]
    ) -> list[str] | None:
        """The values ``argument`` of the template ``uri`` can take, from the folder
        of its nearest collection, or None when ``uri`` is no library's (Decided 6).
        Only that collection's hook runs, for this request's caller; nothing is
        consumed, and nothing the folder hides is shown. The answer never passes
        ``on_read_resource`` middleware (RES-26)."""
        scheme = _scheme_of(uri)
        if scheme is None:
            return None
        found = [cls for cls, (taken, _) in self._added.items() if taken == scheme]
        if not found:
            return None
        # A scheme belongs to one library, so its class is the only one to look in.
        shape = describe(found[0])
        node = next(
            (
                each
                for each in shape.nodes
                if each.listed
                and each.variables
                and _listed_template(scheme, each) == _lowered(uri)
            ),
            None,
        )
        if node is None or argument not in node.variables:
            return []
        above = shape._nearest(node)
        if above is None or any(name not in context for name in above.variables):
            return []
        address = _VARIABLE.sub(lambda found: str(context[found.group(2)]), above.path)
        try:
            folder = await self.folder(f"{scheme}://{address}")
        except NotFound:
            return []
        if folder is None:
            return []
        values: list[str] = []
        for row in folder.rows:
            at = self._node(row["uri"])
            if at is None or at[1] is not node or at[2] is None:
                continue
            got = {k: str(v) for k, v in at[2].items()}
            if any(
                name in context and got.get(name) != str(context[name])
                for name in got
                if name != argument
            ):
                continue
            each = got.get(argument)
            if each is not None and each.startswith(value) and each not in values:
                values.append(each)
        return values

    def check_own(self, uri: object) -> None:
        """Refuses ``uri`` for the server's own resource when it is under a scheme a
        library has: ``mcp.resource``'s refusal."""
        scheme = _scheme_of(uri)
        if scheme is None:
            return
        for cls, (taken, _) in self._added.items():
            if taken == scheme:
                raise ValueError(
                    f"{uri}: {scheme}:// is reserved for library {_who(cls)} in a "
                    "server that has it"
                )

    def _node(
        self, uri: str
    ) -> tuple[type[Library], _Node, dict[str, Any] | None] | None:
        """The node a URI is at, of any kind, with its variables (None for a node
        with none): a concrete node first, then the template with the most literal
        characters, then declaration order (Decided 1, 3). A kubed-mcp name last in
        the URI is no node's (RES-8). Found by pattern; no hook runs."""
        scheme, sep, rest = uri.strip().partition("://")
        scheme = scheme.lower()
        if not sep:
            return None
        if rest.split("?", 1)[0].split("#", 1)[0].rsplit("/", 1)[-1] in _KUBED_NAMES:
            return None
        found: list[tuple[int, int, type[Library], _Node, dict[str, Any] | None]] = []
        for cls, (taken, _) in self._added.items():
            if taken != scheme:
                continue
            for node in describe(cls).nodes:
                if not node.variables:
                    if rest.split("?", 1)[0].split("#", 1)[0] == node.path:
                        return cls, node, None
                    continue
                values = match_uri_template(
                    f"{scheme}://{rest}", _template(scheme, node.path)
                )
                if values is not None:
                    literal = len(_VARIABLE.sub("", node.path))
                    found.append((-literal, node.order, cls, node, values))
        if not found:
            return None
        _, _, cls, node, values = min(found, key=lambda each: each[:2])
        return cls, node, values

    async def _library(self, cls: type[Library]) -> Library:
        """The library built by the container: a singleton, so once."""
        try:
            return await self._container.resolve(cls)
        except Exception as exc:
            log.error(
                "library %s cannot be built: %s: %s", _who(cls), type(exc).__name__, exc
            )
            raise

    async def _invoke(
        self,
        cls: type[Library],
        node: _Node,
        variables: dict[str, Any] | None,
        caller: Caller,
    ) -> Any:
        """The hook's value for one request: the library built by the container, the
        hook called and awaited when it returns an awaitable, with the caller its read
        built."""
        library = await self._library(cls)
        value = getattr(library, node.attr)(
            caller, **{k: str(v) for k, v in (variables or {}).items()}
        )
        if inspect.isawaitable(value):
            value = await value
        return value

    def waits_on(self, uri: str) -> bool:
        """Whether ``uri`` is a waiting item's address whose query, its fragment
        removed, is ``wait=`` alone (RES-16, RES-20): the one query a library address
        takes."""
        at = self._node(uri)
        if at is None or at[1].kind != "item" or at[1].waits is None:
            return False
        return wait_value(uri.split("#", 1)[0].partition("?")[2]) is not None

    def _seconds(self, cls: type[Library], node: _Node, uri: str) -> float | None:
        """How long the read of ``uri`` waits, cut to the library's cap (RES-17); None
        for no wait: no ``wait=``, ``0``, or a bad value, which is warned of once and
        read at once (DLV-5)."""
        if node.waits is None:
            return None
        value = wait_value(uri.split("#", 1)[0].partition("?")[2])
        if value is None:
            return None
        seconds = duration(value)
        if seconds is None:
            if _warn_once(WAIT_SOURCE, value[:64]):
                log.warning(
                    "%s %r is ignored: the read answers at once",
                    WAIT_SOURCE,
                    value[:64],
                )
            return None
        return min(seconds, describe(cls).wait_cap) or None

    async def _pending(
        self,
        cls: type[Library],
        node: _Node,
        variables: dict[str, Any] | None,
        caller: Caller,
    ) -> Awaitable[object] | None:
        """The waits hook's value: None when the value is not about to change, else
        the awaitable that ends when it has (RES-16). An ``async`` hook is awaited once
        for it; a sync one's value is taken as it is, never awaited, since a coroutine
        it returns is the wait itself."""
        assert node.waits is not None
        library = await self._library(cls)
        value = getattr(library, node.waits)(
            caller, **{k: str(v) for k, v in (variables or {}).items()}
        )
        if inspect.iscoroutinefunction(inspect.getattr_static(cls, node.waits)):
            value = await value
        if value is not None and not inspect.isawaitable(value):
            raise TypeError(
                f"the waits hook {node.waits} of library {_who(cls)} returned "
                f"{type(value).__name__}, not None or an awaitable"
            )
        return value

    async def _settled(
        self,
        cls: type[Library],
        node: _Node,
        variables: dict[str, Any] | None,
        caller: Caller,
    ) -> None:
        """Return when the value is no longer about to change: the waits hook, awaited
        when it is ``async``, then what it returned. One wait covers both, so a hook
        that awaits the change itself is still cut to the cap and ended by the stop.
        An awaitable that ends in another awaitable is a ``TypeError`` (RES-18): most
        likely an ``async`` hook a plain decorator hid, its real wait never run."""
        pending = await self._pending(cls, node, variables, caller)
        if pending is None:
            return
        ended = await unshared(pending)
        if inspect.isawaitable(ended):
            if inspect.iscoroutine(ended):
                ended.close()  # never run, so never "never awaited"
            raise TypeError(
                f"the waits hook {node.waits} of library {_who(cls)} gave an "
                f"awaitable that ends in {type(ended).__name__}, another awaitable"
            )

    def _stop_event(self) -> asyncio.Event | None:
        """The event set when the server begins to stop; None when nothing stops it."""
        return None if self._stop is None else self._stop.event()

    def _stopping(self) -> bool:
        """Whether the server has begun to stop: a wait asked then is no wait."""
        return self._stop is not None and self._stop.stopping

    async def read(
        self,
        cls: type[Library],
        node: _Node,
        uri: str,
        variables: dict[str, Any] | None,
    ) -> ResourceResult:
        """One read: the hook runs here and nowhere else. A None is the standard miss,
        and a ``NotFound`` the miss with its reason (RES-24); anything else the hook
        raises is logged and answered as an internal error, none of its text sent.
        A ``ResourceResult`` or ``ResourceContent`` is served as given, its media type
        kept (RES-23); any other value is the node's. Text is written in the request's
        prefix form (RES-13), on a copy: what the hook returned is never changed.

        A ``?wait=`` on a waiting item runs its waits hook first, with the same caller,
        and waits on the hook and what it returns until they end, the wait is over or
        the server stops; a server already stopping waits no more (RES-16 to RES-21).
        What the hook or its awaitable raises is answered as the read's own would be."""
        seconds = self._seconds(cls, node, uri)
        try:
            caller = _caller()
            if seconds is not None and not self._stopping():
                settled = self._settled(cls, node, variables, caller)
                await until(settled, seconds, self._stop_event())
            value = await self._invoke(cls, node, variables, caller)
        except NotFound as exc:
            raise _Miss(uri, exc.reason) from None
        except Exception:
            log.error(
                "the %s %r of library %s failed",
                node.kind,
                node.path,
                _who(cls),
                exc_info=True,
            )
            raise _internal_error() from None
        if value is None:
            raise _Miss(uri)
        if isinstance(value, ResourceResult):
            return value.model_copy(
                update={"contents": [self._text_written(c) for c in value.contents]}
            )
        if not isinstance(value, ResourceContent):
            value = ResourceContent(value, mime_type=node.mime_type)
        return ResourceResult([self._text_written(value)])

    def _text_written(self, content: ResourceContent) -> ResourceContent:
        """``content``, or a copy with its text written (RES-13): bytes stay as sent."""
        if not isinstance(content.content, str):
            return content
        return content.model_copy(update={"content": self._written(content.content)})

    def _written(self, text: str) -> str:
        """``text`` with its addresses in the request's prefix form (GW-5): every
        scheme the server serves."""
        return _write(text, _resolved().prefix, _schemes_of(self._server()))

    async def _listing(
        self,
        cls: type[Library],
        node: _Node,
        variables: dict[str, Any] | None,
    ) -> list[Entry] | None:
        """The collection's hook for this request, checked; None for a miss, and the
        hook's ``NotFound`` raised on."""
        listed = await self._invoke(cls, node, variables, _caller())
        if listed is None:
            return None
        out = list(listed)
        for each in out:
            if not isinstance(each, Entry):
                raise TypeError(
                    f"the collection {node.path!r} of library {_who(cls)} lists "
                    f"{type(each).__name__}, not Entry"
                )
        return out

    async def entries(self, uri: str) -> list[Entry] | None:
        """The collection at ``uri``, listed by its hook for this request, or None
        when no collection is there (the hook returns None or raises ``NotFound``,
        RES-3). Nothing is cached."""
        at = self._node(uri)
        if at is None or at[1].kind != "collection":
            return None
        try:
            return await self._listing(*at)
        except NotFound:
            return None

    async def folder(self, uri: str) -> Folder | None:
        """What is in the folder at ``uri``, or None when no collection is there or
        its hook returns None (Decided 5). The hook runs here, once per call. Its
        ``NotFound`` is raised on, for the miss to carry its reason (RES-24), and so
        is one for an address with a query (RES-25). A hook that raises anything else
        is logged with its traceback and answered as an internal error that carries
        none of its text. Its rows never pass ``on_read_resource`` middleware: a
        folder read and a completion are not reads (RES-26)."""
        if self.queried(uri):
            raise NotFound(NO_QUERY)
        at = self._node(uri)
        if at is None or at[1].kind != "collection":
            return None
        cls, node, variables = at
        try:
            return await self._folder(cls, node, variables)
        except NotFound:
            raise
        except Exception:
            log.error(
                "the collection %r of library %s failed",
                node.path,
                _who(cls),
                exc_info=True,
            )
            raise _internal_error() from None

    def queried(self, uri: str) -> bool:
        """Whether ``uri`` is an address of a library's scheme that carries a query,
        which is a miss (RES-25); a ``?`` in its fragment is not one. The one query an
        item declares, ``?wait=`` alone on a waiting item (RES-16 to RES-21), is let
        through by ``waits_on``; ``folder`` refuses every query, since a folder never
        waits."""
        return _scheme_of(uri) in self.schemes and "?" in uri.split("#", 1)[0]

    async def _folder(
        self, cls: type[Library], node: _Node, variables: dict[str, Any] | None
    ) -> Folder | None:
        listed = await self._listing(cls, node, variables)
        if listed is None:
            return None
        shape = describe(cls)
        scheme = shape.scheme
        filled = variables or {}

        def fill(path: str) -> str:
            return _VARIABLE.sub(
                lambda found: str(filled.get(found.group(2), found.group(0))), path
            )

        def row(path: str, name: str | None, description, mime, meta=None) -> dict:
            at_path = self._node(f"{scheme}://{path}")
            declared = at_path[1] if at_path is not None else None
            if declared is not None:
                description = description or declared.description
                if mime is None:
                    mime = (
                        INODE_DIRECTORY
                        if declared.kind == "collection"
                        else declared.mime_type
                    )
            return _wire(
                mcp_types.Resource(
                    uri=f"{scheme}://{path}",
                    name=name or path,
                    description=description,
                    mimeType=mime,
                    meta=meta,
                )
            )

        rows: list[dict] = []
        seen: set[str] = set()
        for entry in listed:
            if entry.path in seen:
                continue
            at_entry = self._node(f"{scheme}://{entry.path}")
            if at_entry is not None and not at_entry[1].listed:
                continue
            seen.add(entry.path)
            rows.append(
                row(
                    entry.path,
                    entry.name,
                    entry.description,
                    entry.mime_type,
                    None if entry.meta is None else dict(entry.meta),
                )
            )
        templates: list[dict] = []
        for member in shape.members(node):
            if not member.listed:
                continue
            path = fill(member.path)
            fixed = "{" not in path
            if fixed and path not in seen:
                rows.append(row(path, member.name, None, None))
            if not fixed or member.waits:
                template = {
                    "uriTemplate": _listed_template(scheme, member, path),
                    "name": member.name,
                    "description": member.description,
                }
                templates.append({k: v for k, v in template.items() if v is not None})
        return Folder(rows, templates)


def _template(scheme: str, path: str) -> str:
    """The node's address as FastMCP spells a template: ``{+name}``, a value that
    takes slashes, is its ``{name*}``."""

    def spell(found: re.Match[str]) -> str:
        return "{" + found.group(2) + ("*" if found.group(1) else "") + "}"

    return f"{scheme}://{_VARIABLE.sub(spell, path)}"


def _listed_template(scheme: str, node: _Node, path: str | None = None) -> str:
    """``node``'s template as it is listed and written: ``_template`` of ``path``
    (its own path when None), then ``{?wait}`` when the item waits (RES-17). The
    template a read is matched against stays the path alone."""
    spelled = _template(scheme, node.path if path is None else path)
    return spelled + "{?wait}" if node.waits else spelled


def _declared(node: _Node) -> dict[str, Any]:
    return {
        "name": node.name,
        "description": node.description,
        "mime_type": node.mime_type or "text/plain",
    }


class _NodeResource(Resource):
    """A node with no variables, read through the registry."""

    _libraries: Libraries = PrivateAttr()
    _cls: type[Library] = PrivateAttr()
    _node: _Node = PrivateAttr()

    async def _read(self) -> ResourceResult:
        return await self._libraries.read(self._cls, self._node, str(self.uri), None)


class _Row(Resource):
    """A row of ``resources/list``, listing-only: it is the wire row as declared, and a
    read never reaches it, since FastMCP finds a resource through ``_get_resource``."""

    _row: mcp_types.Resource = PrivateAttr()

    def to_mcp_resource(self, **overrides: Any) -> mcp_types.Resource:
        # From self, so a transform's change (a namespace, a name) reaches the row; the
        # media type is the one rule kept from the declaration (M-6).
        data = {
            "uri": str(self.uri),
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "mimeType": self._row.mime_type,
            "meta": self.meta,
        }
        data.update(overrides)
        return mcp_types.Resource(**{k: v for k, v in data.items() if v is not None})

    async def _read(self) -> ResourceResult:
        raise _Miss(str(self.uri))


class _NodeTemplate(ResourceTemplate):
    """An item or special with variables, read through the registry."""

    _libraries: Libraries = PrivateAttr()
    _cls: type[Library] = PrivateAttr()
    _node: _Node = PrivateAttr()

    async def _read(self, uri: str, params: dict[str, Any]) -> ResourceResult:
        return await self._libraries.read(self._cls, self._node, uri, params)


class _RowTemplate(ResourceTemplate):
    """A row of ``resources/templates/list``, listing-only like ``_Row``: the wire row
    as declared, with no media type of its own invented (M-6)."""

    _row: mcp_types.ResourceTemplate = PrivateAttr()

    def to_mcp_template(self, **overrides: Any) -> mcp_types.ResourceTemplate:
        data = {
            "uriTemplate": self.uri_template,
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "mimeType": self._row.mime_type,
            "meta": self.meta,
        }
        data.update(overrides)
        return mcp_types.ResourceTemplate(
            **{k: v for k, v in data.items() if v is not None}
        )

    async def _read(self, uri: str, params: dict[str, Any]) -> ResourceResult:
        raise _Miss(uri)


class _IndexResource(Resource):
    """``_index.md`` or ``_index.json`` beside a collection, read through the registry:
    the collection's hook runs here and nowhere else."""

    _libraries: Libraries = PrivateAttr()

    async def _read(self) -> ResourceResult:
        uri = str(self.uri)
        try:
            folder = await self._libraries.folder(uri.rpartition("/")[0])
        except NotFound as exc:
            raise _Miss(uri, exc.reason) from None
        if folder is None:
            raise _Miss(uri)
        index = _index_of(uri, folder.rows, folder.templates)
        return ResourceResult(
            [
                ResourceContent(
                    self._libraries._written(index.text), mime_type=index.mime_type
                )
            ]
        )


class _Queried(Resource):
    """A library address read with a query: the miss that says so, no hook run
    (RES-25)."""

    async def _read(self) -> ResourceResult:
        raise _Miss(str(self.uri), NO_QUERY)


_INDEX_MIMES = {INDEX_MD: "text/markdown", INDEX_JSON: "application/json"}


class _LibraryFolders(ServerExtension):
    """The extension a server's libraries bring: ``resources/directory/read`` over
    every provider on the server that knows its folders, unless a plugin's extension
    bound it first (``skills._with_directory_read``)."""

    identifier = FOLDERS_ID

    def settings(self) -> dict:
        return {"directoryRead": True}

    def methods(self) -> Sequence[MethodBinding]:
        return _with_directory_read(self, ())

    def clone(self) -> _LibraryFolders:
        return type(self)()

    async def children(self, uri: str) -> list[dict] | None:
        return await _served_children(self.server, uri)


class LibraryProvider(Provider):
    """The server's one provider of its libraries' items and specials. It finds a
    node by pattern and never calls a hook: the hook runs in ``_read`` (Found)."""

    def __init__(self, libraries: Libraries) -> None:
        super().__init__()
        self._libraries = libraries

    async def get_tasks(self) -> list:
        return []  # see plugins._Prompts.get_tasks

    async def children(self, uri: str) -> list[dict] | None:
        """The rows of folder ``uri`` (``skills.Folders``), or None."""
        folder = await self._libraries.folder(uri)
        return None if folder is None else folder.rows

    async def _list_resources(self) -> list[Resource]:
        """Every library's rows (RES-9), from declarations: no hook runs, and the
        request's inputs and the cap do not apply (DLV-8, DLV-17)."""
        rows = []
        for each in self._libraries.listing().resources:
            row = _Row(uri=each.uri, name=each.name, description=each.description)
            row._row = each
            rows.append(row)
        return rows

    async def _list_resource_templates(self) -> list[ResourceTemplate]:
        """Every library's templates (RES-9, RES-10): listed nodes with a variable,
        from declarations, no hook run."""
        out = []
        for each in self._libraries.listing().templates:
            names = re.findall(r"\{(\w+)\*?\}", each.uri_template)
            row = _RowTemplate(
                uri_template=each.uri_template,
                name=each.name,
                description=each.description,
                parameters={
                    "type": "object",
                    "properties": {v: {"type": "string"} for v in names},
                    "required": names,
                },
            )
            row._row = each
            out.append(row)
        return out

    async def _get_resource(
        self, uri: str, version: VersionSpec | None = None
    ) -> Resource | None:
        if self._libraries.queried(uri) and not self._libraries.waits_on(uri):
            return _Queried(uri=uri, name=uri.split("://", 1)[-1])
        parent, _, name = uri.rpartition("/")
        if name in _INDEX_MIMES:
            # Found by pattern: whether the folder holds anything is the read's to
            # find out, so a lookup runs no hook.
            beside = self._libraries._node(parent)
            if beside is None or beside[1].kind != "collection":
                return None
            index = _IndexResource(
                uri=uri,
                name=uri.split("://", 1)[-1],
                description=f"What is in {parent}",
                mime_type=_INDEX_MIMES[name],
            )
            index._libraries = self._libraries
            return index
        at = self._libraries._node(uri)
        if at is None or at[1].kind == "collection" or at[2] is not None:
            return None
        cls, node, _ = at
        resource = _NodeResource(uri=uri, **_declared(node))
        resource._libraries, resource._cls, resource._node = self._libraries, cls, node
        return resource

    async def _get_resource_template(
        self, uri: str, version: VersionSpec | None = None
    ) -> ResourceTemplate | None:
        at = self._libraries._node(uri)
        if at is None or at[1].kind == "collection" or at[2] is None:
            return None
        cls, node, _ = at
        scheme = describe(cls).scheme
        template = _NodeTemplate(
            uri_template=_template(scheme, node.path),
            parameters={
                "type": "object",
                "properties": {v: {"type": "string"} for v in node.variables},
                "required": list(node.variables),
            },
            **_declared(node),
        )
        template._libraries, template._cls, template._node = (
            self._libraries,
            cls,
            node,
        )
        return template
