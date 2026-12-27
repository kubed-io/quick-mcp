"""Connections: a server's backends, each under the URL prefix it answers, and the group
of providers that read through them (CON-1 to CON-9).

Private: ``kubed.mcp`` exports ``Connections``, ``Connection`` and
``ConnectionProvider``. It imports no FastMCP (FAC-11).
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any, Protocol

from ._config import _userinfo_masked
from ._references import PREFIXES, SCHEME, Resolver
from .entrypoints import Group

if TYPE_CHECKING:
    from .container import Container

# ENT-14: no base, as ConnectionProvider is a protocol, and no scheme_attr, as a
# provider is picked by name.
PROVIDERS = Group("providers.mcp.kubed.io")


@dataclasses.dataclass(frozen=True)
class Connection:
    """One link to one backend: the prefix it answers, the server's settings for it,
    which kubed-mcp never looks inside, and its provider's name, or ``None`` for one
    that carries its settings and answers no value (CON-4)."""

    prefix: str
    settings: Any
    provider: str | None = None


class ConnectionProvider(Protocol):
    """The code for one kind of backend, in the group ``providers.mcp.kubed.io``
    (CON-5): ``read`` returns the text at ``url`` through ``connection``, and raises
    ``LookupError`` when it finds nothing."""

    def read(self, connection: Connection, url: str) -> str: ...


def _form(text: str) -> str:
    """``text`` as a prefix and a URL are compared (CON-2): the scheme lowercased, and
    for ``http`` and ``https`` the host too, the authority after its last ``@``."""
    scheme, sep, rest = text.partition("://")
    if not sep:
        return text
    scheme = scheme.lower()
    if scheme in ("http", "https"):
        end = min((i for i in map(rest.find, "/?#") if i >= 0), default=len(rest))
        at = rest.rfind("@", 0, end) + 1
        rest = rest[:at] + rest[at:end].lower() + rest[end:]
    return f"{scheme}://{rest}"


class Connections:
    """The server's connections, by prefix (CON-2): ``env://`` and ``file://`` from the
    start, then each one the server registers. Injectable, and ``mcp.connections``."""

    def __init__(self, resolver: Resolver, container: Container) -> None:
        self._resolver = resolver
        self._container = container
        self._by_form: dict[str, Connection] = {
            prefix: Connection(prefix, None) for prefix in PREFIXES
        }
        # Whether the server has added one of its own (HLT-11).
        self._registered = False

    @property
    def _prefixes(self) -> tuple[str, ...]:
        """Every prefix as written: ``env://`` and ``file://``, then in the order
        added."""
        return tuple(c.prefix for c in self._by_form.values())

    def find(self, url: str) -> Connection | None:
        """The connection with the longest prefix ``url`` starts with, or ``None``."""
        form = _form(url)
        found = [key for key in self._by_form if form.startswith(key)]
        return self._by_form[max(found, key=len)] if found else None

    def _add(self, prefix: str, settings: Any, provider: str | None) -> Connection:
        """Registers a connection, or refuses it with nothing registered (CON-2,
        CON-3)."""
        shown = _userinfo_masked(prefix)
        form = _form(prefix)
        if SCHEME.match(prefix) is None:
            raise ValueError(
                f"{shown}: a connection's prefix starts with a scheme and ://"
            )
        if not prefix.endswith("/"):
            raise ValueError(f"{shown}: a connection's prefix ends in /")
        if form.startswith(PREFIXES):
            raise ValueError(
                f"{shown}: env:// and file:// are kubed-mcp's own connections"
            )
        other = self._by_form.get(form)
        if other is not None:
            raise ValueError(
                f"{shown}: a connection is already registered as "
                f"{_userinfo_masked(other.prefix)}"
            )
        if provider is not None and provider not in PROVIDERS.names:
            names = ", ".join(PROVIDERS.names) or "none"
            raise ValueError(
                f"no provider {provider!r} in {PROVIDERS.name} (installed: {names})"
            )
        connection = Connection(prefix, settings, provider)
        self._by_form[form] = connection
        self._registered = True
        return connection
