"""Connections: a server's backends, each under the URL prefix it answers, and the group
of providers that read through them (CON-1 to CON-10).

Private: ``kubed.mcp`` exports ``Connections``, ``Connection`` and
``ConnectionProvider``. It imports no FastMCP (FAC-11).
"""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

from ._config import ConfigError, _userinfo_masked
from ._references import PREFIXES, SCHEME, Resolver, _read_opened, _ReadFailed
from .entrypoints import Group, _dist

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
    # Out of the repr: the settings may hold a token, and a provider may log this.
    settings: Any = dataclasses.field(repr=False)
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
        # Set once the start has checked the references (CON-3).
        self._fixed = False
        # Each provider built, by name, and the lock its first build holds (ENT-14).
        self._built: dict[str, ConnectionProvider] = {}
        self._building: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()

    @property
    def _prefixes(self) -> tuple[str, ...]:
        """Every prefix as written: ``env://`` and ``file://``, then in the order
        added."""
        return tuple(c.prefix for c in self._by_form.values())

    def _fix(self) -> None:
        """Refuse every connection added from now on: the start has checked the
        references against these (CON-3)."""
        self._fixed = True

    def find(self, url: str) -> Connection | None:
        """The connection with the longest prefix ``url`` starts with, or ``None``."""
        form = _form(url)
        found = [key for key in self._by_form if form.startswith(key)]
        return self._by_form[max(found, key=len)] if found else None

    def _add(self, prefix: str, settings: Any, provider: str | None) -> Connection:
        """Registers a connection, or refuses it with nothing registered (CON-2,
        CON-3)."""
        if self._fixed:
            raise RuntimeError(
                "connections are fixed once the server has started: call "
                "mcp.add_connection before run()"
            )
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

    def read(self, url: str, *, rule: Callable[[str], str | None] | None) -> str:
        """The text at ``url``, through the connection it belongs to (CON-8).

        ``rule`` runs first, on every call: a reason it gives refuses the read, and
        ``None`` lets it go on; ``rule=None`` sets no limit. The rule, and the read,
        take the URL in CON-2's matched form. ``env://`` reads as the load did, and
        ``file://`` from one open file, the rule running again on ``file://`` and that
        file's real path (CON-10). A read that fails raises a ``ConfigError`` naming
        the URL, masked, and why, never with a value or an exception's text.
        """
        # The rule sees the URL as CON-2 matches it, so no case slips past it (CON-8).
        form = _form(url)
        judge = None if rule is None else _judge(rule)
        try:
            if judge is not None:
                judge(form)
            return self._read(form, judge)
        except _ReadFailed as failed:
            reason = failed.args[0]
        raise ConfigError(f"{_userinfo_masked(url)}: {reason}")

    def _read(self, url: str, judge: Callable[[str], None] | None = None) -> str:
        """``read`` without the rule's first call, raising ``_ReadFailed`` with its
        reason, which ``missing`` says is that the provider found nothing (CFG-28).
        ``judge`` judges the real path of a ``file://`` read (CON-10)."""
        connection = self.find(url)
        if connection is None or (
            connection.provider is None and connection.prefix not in PREFIXES
        ):
            raise _ReadFailed(
                "no connection answers values at this URL's prefix", missing=False
            )
        if connection.provider is None:
            # The scheme as the load's resolver knows it, the rest as written.
            rest = url[len(connection.prefix) :]
            try:
                if connection.prefix == "file://":
                    return _read_opened(rest, self._resolver._cwd, judge)
                return self._resolver.reader(connection.prefix + rest)()
            except _ReadFailed as failed:
                raise _ReadFailed(
                    _userinfo_masked(failed.args[0]), missing=failed.missing
                ) from None
        name = connection.provider
        provider = self._provider(name)
        try:
            text = provider.read(connection, url)
        except LookupError:
            raise _ReadFailed("nothing found") from None
        except Exception as exc:  # noqa: BLE001 - named by its type alone (CON-5)
            raise _ReadFailed(
                f"the provider {name!r} raised {type(exc).__name__}", missing=False
            ) from None
        if not text.strip():
            raise _ReadFailed("blank text")
        return text

    def _provider(self, name: str) -> ConnectionProvider:
        """The provider ``name``, built on its first read and kept, built once when
        two reads need it at once (ENT-14). One that can't be built isn't kept."""
        with self._lock:
            lock = self._building.setdefault(name, threading.Lock())
        with lock:
            built = self._built.get(name)
            if built is None:
                built = self._build(name)
                self._built[name] = built
        return built

    def _build(self, name: str) -> ConnectionProvider:
        cls: Any = None
        try:
            cls = PROVIDERS.get(name)
            return self._container.build_now(cls)
        except Exception as exc:  # noqa: BLE001 - named by its type alone
            by = _registered_by(name, cls)
            raise _ReadFailed(
                f"{PROVIDERS.name}: {name!r} can't be built ({by}): "
                f"{type(exc).__name__}",
                missing=False,
            ) from None


def _judge(rule: Callable[[str], str | None]) -> Callable[[str], None]:
    """``rule`` as a call that raises ``_ReadFailed`` with CON-8's reason when the
    rule refuses a URL or raises, and returns when it lets the read go on."""

    def judge(url: str) -> None:
        try:
            refused = rule(url)
        except Exception as exc:  # noqa: BLE001 - named by its type alone
            raise _ReadFailed(f"the rule raised {type(exc).__name__}") from None
        if refused is not None:
            raise _ReadFailed(f"refused: {refused}")

    return judge


def _registered_by(name: str, cls: Any) -> str:
    """Who registered the provider ``name``, for a message: its distribution, read
    from the metadata when its class didn't import."""
    if cls is not None:
        return PROVIDERS.registered_by(cls)
    point = PROVIDERS._read().get(name)
    return (
        "an added implementation" if point is None else f"registered by {_dist(point)}"
    )
