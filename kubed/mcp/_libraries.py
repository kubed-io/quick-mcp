"""The registry of a server's resource libraries (RES-4, RES-5, RES-6)."""

from __future__ import annotations

import weakref
from typing import TYPE_CHECKING

from .container import SINGLETON, Recipe
from .plugins import _own_resource
from .resources import Library, LibraryError, describe, libraries_group

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from .container import Container
    from .entrypoints import Group
    from .plugins import Plugins

# The seam #179 reads: a server's libraries, gone with the server.
_LIBRARIES: weakref.WeakKeyDictionary[FastMCP, Libraries] = weakref.WeakKeyDictionary()

_ADDED = "add_library"


def _scheme_of(uri: object) -> str | None:
    """The scheme of a URI or a URI template, lowercase and stripped as the plugin
    layer compares them, or None for anything but a string with one."""
    if not isinstance(uri, str):
        return None
    scheme, sep, _ = uri.strip().partition("://")
    return scheme.lower() if sep else None


def _who(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


class Libraries:
    """What a server's libraries are: added, checked and recorded. It serves no read."""

    def __init__(
        self, server: FastMCP, container: Container, plugins: Plugins, name: str
    ) -> None:
        # Weak: the registry is keyed by the server, and a value that held it would
        # keep its own key alive.
        self._server = weakref.ref(server)
        self._container = container
        self._plugins = weakref.ref(plugins)
        self.group: Group | None = libraries_group(name)
        self._added: dict[
            type[Library], tuple[str, str]
        ] = {}  # cls -> (scheme, source)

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
        self._added[cls] = (scheme, source)
        if instance is not None:
            self._container.provide(cls, instance)
        else:
            self._container.register(cls, Recipe(cls, SINGLETON))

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
