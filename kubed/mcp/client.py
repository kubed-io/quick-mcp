"""The resolved client of a request: a short known name and what the request said.

A leaf module: it imports only the standard library, so nothing that reads a request
lives here (CLT-16).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

__all__ = ["Client", "current"]

Source = Literal["explicit", "request", "session", "user_agent", "none"]

_TOKEN = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
_USER_AGENT_MAX = 256
_WARN_MAX = 64

# Layers, lowest first: a tie between rows goes to the higher one.
_LAYERS = {"builtin": 0, "config": 1, "code": 2}


@dataclass(frozen=True)
class Client:
    """The answer for one request (CLT-2): ``name`` is None when no step named it."""

    name: str | None = None
    raw_name: str | None = None
    version: str | None = None
    user_agent: str | None = None
    source: Source = "none"


@dataclass(frozen=True)
class _Row:
    name: str
    client_info: tuple[str, ...] = ()
    user_agent: tuple[str, ...] = ()


# CLT-7. Go-http-client and node name a language's HTTP library, not a client: they
# are guesses, and only ever answer at the user_agent step.
_BUILTIN_ROWS = (
    _Row("claude", ("claude-code",), ("claude-code",)),
    _Row("antigravity", ("antigravity-client",), ("go-http-client",)),
    _Row("codex", ("codex-mcp-client",), ("codex-mcp-client",)),
    _Row("gemini", ("gemini-cli-mcp-client",), ("node",)),
    _Row("vscode", ("Visual Studio Code",)),
    _Row("cursor", ("cursor-vscode",)),
)
_BUILTIN_IGNORED = ("agentgateway",)


def _names(what: str, value: object) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise ValueError(f"{what} must be a tuple of non-empty strings, not {value!r}")
    for item in value:
        if not isinstance(item, str) or not item:
            raise ValueError(f"{what} must hold non-empty strings, not {item!r}")
    return tuple(value)


def _read(info: Any) -> tuple[str, str | None] | None:
    """(name, version) of a ``clientInfo``, or None when it is not one."""
    name = getattr(info, "name", None)
    if not isinstance(name, str) or not name:
        return None
    version = getattr(info, "version", None)
    return name, version if isinstance(version, str) and version else None


class _Clients:
    """The table of known clients and the cascade for one server (CLT-3 to CLT-9)."""

    def __init__(self, header_prefix: str | None = None) -> None:
        self._headers = (
            [f"{header_prefix.lower()}-client"] if header_prefix else []
        ) + ["x-mcp-client"]
        self._header_names = ([f"{header_prefix}-Client"] if header_prefix else []) + [
            "X-MCP-Client"
        ]
        self._rows: list[tuple[int, _Row]] = [(0, row) for row in _BUILTIN_ROWS]
        self._ignored: list[str] = list(_BUILTIN_IGNORED)

    def add(
        self,
        name: str,
        *,
        client_info: Sequence[str] = (),
        user_agent: Sequence[str] = (),
        layer: str = "code",
    ) -> None:
        """Add a row (CLT-9); a ``ValueError`` adds nothing."""
        if layer not in _LAYERS:
            raise ValueError(f"layer must be 'config' or 'code', not {layer!r}")
        if not isinstance(name, str) or not _TOKEN.fullmatch(name):
            raise ValueError(
                f"client name {name!r} is not a token (a-z, 0-9, '.', '_', '-')"
            )
        prefixes = _names("client_info", client_info)
        products = tuple(p.lower() for p in _names("user_agent", user_agent))
        self._rows.append((_LAYERS[layer], _Row(name, prefixes, products)))

    def ignore(self, *names: str, layer: str = "code") -> None:
        """Skip a gateway's own ``clientInfo`` names (CLT-6)."""
        if layer not in _LAYERS:
            raise ValueError(f"layer must be 'config' or 'code', not {layer!r}")
        self._ignored.extend(_names("names", names))

    def resolve(
        self,
        values: tuple[Mapping[str, Sequence[str]], Mapping[str, Sequence[str]]] | None,
        request: Any,
        session: Any,
        *,
        warn: Callable[[str, str], None] | None = None,
    ) -> Client:
        """The ``Client`` of one request: ``values`` is ``request_values()``'s pair."""
        query, headers = values if values is not None else ({}, {})
        ua_values = headers.get("user-agent")
        agent = ua_values[0] if ua_values and ua_values[0] else None
        user_agent = agent[:_USER_AGENT_MAX] if agent is not None else None

        infos = [self._info(request), self._info(session)]
        found = next((i for i in infos if i is not None), None)
        raw_name, version = found if found is not None else (None, None)

        name: str | None = None
        source: Source = "none"
        explicit = self._explicit(query, headers, warn)
        if explicit is not None:
            name, source = explicit, "explicit"
        else:
            for step, info in zip(("request", "session"), infos, strict=True):
                matched = self._by_client_info(info[0]) if info is not None else None
                if matched is not None:
                    name, source = matched, step  # type: ignore[assignment]
                    break
            else:
                product = self._product(agent)
                matched = self._by_product(product[0]) if product else None
                if matched is not None:
                    name, source = matched, "user_agent"
                    if version is None and product is not None:
                        version = product[1]
        return Client(name, raw_name, version, user_agent, source)

    def _info(self, info: Any) -> tuple[str, str | None] | None:
        """(name, version) when ``info`` is a client's, not a gateway's."""
        read = _read(info)
        if read is None:
            return None
        lowered = read[0].lower()
        if any(lowered.startswith(g.lower()) for g in self._ignored):
            return None
        return read

    def _best(self, rows: Sequence[tuple[int, int, str]]) -> str | None:
        return max(rows)[2] if rows else None

    def _by_client_info(self, name: str) -> str | None:
        hits = [
            (len(prefix), layer, row.name)
            for layer, row in self._rows
            for prefix in row.client_info
            if name.startswith(prefix)
        ]
        return self._best(hits)

    def _by_product(self, product: str) -> str | None:
        hits = [
            (0, layer, row.name)
            for layer, row in self._rows
            if product in row.user_agent
        ]
        return self._best(hits)

    @staticmethod
    def _product(agent: str | None) -> tuple[str, str | None] | None:
        """(lower-cased product, version after its '/') of a ``User-Agent``."""
        if not agent or not agent.split():
            return None
        token = agent.split()[0]
        product, _, version = token.partition("/")
        return product.lower(), version or None

    def _explicit(
        self,
        query: Mapping[str, Sequence[str]],
        headers: Mapping[str, Sequence[str]],
        warn: Callable[[str, str], None] | None,
    ) -> str | None:
        sources = [
            (f"header {label}", headers.get(key))
            for label, key in zip(self._header_names, self._headers, strict=True)
        ] + [("query parameter client", query.get("client"))]
        for label, found in sources:
            raw = found[0] if found else None
            if raw is None:
                continue
            value = raw.strip().lower()
            if not value:
                continue
            if _TOKEN.fullmatch(value):
                return value
            if warn is not None:
                warn(label, raw[:_WARN_MAX])
        return None


def current() -> Client:
    """The ``Client`` of the request being served, resolved once (CLT-11)."""
    from kubed.mcp.delivery import _resolved

    return _resolved().client
