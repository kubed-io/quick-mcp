"""What a gateway says about itself, and how its prefix is written into text.

A gateway in front of this server rewrites the structured fields of what it relays
(names, URIs), never the text of a skill or a prompt. So a skill that links to
``skill://lib/guide/SKILL.md`` would send the model to an address the gateway does
not serve. A client names the gateway's prefix, and ``prefixed`` writes it into
those addresses. ``unprefixed`` takes it off one address. For a client's own
``resources/read`` the prefix is taken at FastMCP's low-level server, before FastMCP
looks the address up (APP-19); ``_TakeThePrefix`` takes it for the extension methods
and for a read made inside another request.
"""

from __future__ import annotations

import re
import weakref
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from functools import lru_cache
from typing import TYPE_CHECKING, Any, TypeVar

import mcp_types
from fastmcp.exceptions import FastMCPError, NotFoundError
from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult

from kubed.mcp.delivery import _INPUTS, _PREFIX, _resolved
from kubed.mcp.request import get_context, get_http_request
from kubed.mcp.skills import FolderNotFound
from mcp.shared.exceptions import MCPError

if TYPE_CHECKING:
    from fastmcp import FastMCP

_T = TypeVar("_T")

SCHEMES = ("skill", "prompt", "agent", "rule")


def _target(prefix: str) -> str:
    """The target ``prefix`` names: ``kb+`` is ``kb`` (GW-13)."""
    return prefix[:-1]


def _schemes_of(server: FastMCP | None) -> tuple[str, ...]:
    """The schemes ``server`` serves: the plugins' (``SCHEMES``), then its libraries',
    sorted. None, or a server with no library, has the plugins' alone (GW-11)."""
    # _libraries imports plugins, which imports this module.
    from kubed.mcp._libraries import _LIBRARIES

    libraries = None if server is None else _LIBRARIES.get(server)
    if libraries is None:
        return SCHEMES
    return (*SCHEMES, *sorted(libraries.schemes - set(SCHEMES)))


def _current_server() -> FastMCP | None:
    """The server of the current request: the context's, else the one FastMCP keeps on
    the app of an HTTP request, else None."""
    with suppress(RuntimeError):  # no context
        return get_context().fastmcp
    with suppress(RuntimeError):  # no request
        return getattr(get_http_request().app.state, "fastmcp_server", None)
    return None


@lru_cache(maxsize=128)
def _writer(prefix: str, schemes: tuple[str, ...]) -> re.Pattern[str]:
    """The pattern ``_write`` finds an address to write by, for ``prefix``."""
    target = _target(prefix)
    never = "(?!)"  # an alternative for a scheme ``schemes`` lacks: matches nothing
    kept = "|".join(re.escape(s) for s in schemes if s != "skill")
    kept = rf"(?=(?:{kept})://)" if kept else never
    skill = "skill" in schemes
    return re.compile(
        r"(?<![A-Za-z0-9+.-])(?:"
        rf"(?P<old>{re.escape(prefix) + 'skill://' if skill else never})"
        rf"|(?P<kept>{re.escape(prefix)}){kept}"
        rf"|(?P<skill>{'skill://' if skill else never})(?!{re.escape(target)}/)"
        rf"|{kept}"
        ")"
    )


def _write(text: str, prefix: str | None, schemes: tuple[str, ...]) -> str:
    """``text`` with each address of ``schemes`` written in ``prefix``'s form.

    Behind a gateway the form is GW-13's: ``skill://x`` is ``skill://<target>/x``, as
    agentgateway 1.8 lists it, and every other scheme, a library's too, takes the
    prefix, ``<prefix>prompt://x``. The pre-1.8 ``<prefix>skill://x`` is rewritten to
    the new form. An address already in either current form is left alone, so the
    result is idempotent, and so is another target's. With no prefix it is ``text``
    itself. A prefix that is not valid is a ``ValueError``.
    """
    if prefix is None:
        return text
    _valid(prefix)
    target = _target(prefix)

    def write(found: re.Match[str]) -> str:
        if found["old"] or found["skill"]:
            return f"skill://{target}/"
        if found["kept"]:
            return found[0]
        return prefix

    return _writer(prefix, schemes).sub(write, text)


def prefixed(text: str, prefix: str | None) -> str:
    """``text`` with each address of a scheme this server serves written in
    ``prefix``'s form (``_write``): the plugins' and, in a request, its libraries'.
    Off a request it is the plugins' alone (GW-11)."""
    if prefix is None:
        return text
    return _write(text, prefix, _schemes_of(_current_server()))


def _take(uri: str, prefix: str | None, schemes: tuple[str, ...]) -> str:
    """``uri`` less ``prefix``, the inverse of ``_write`` for one address.

    Both forms of GW-13 are taken off: ``<prefix><scheme>://x`` and
    ``skill://<target>/x`` are ``<scheme>://x``. ``uri`` itself is returned for any
    other address, and when ``prefix`` is None, so ``skill://kb/x`` is then a plain
    address. It is one address, not text, and it resolves no dot segment. A prefix that
    is not valid is a ``ValueError``.
    """
    if prefix is None:
        return uri
    _valid(prefix)
    gateway = f"skill://{_target(prefix)}/"
    if uri.startswith(gateway):
        return "skill://" + uri[len(gateway) :]
    if uri.startswith(prefix) and uri[len(prefix) :].startswith(
        tuple(f"{scheme}://" for scheme in schemes)
    ):
        return uri[len(prefix) :]
    return uri


def unprefixed(uri: str, prefix: str | None = None) -> str:
    """``uri`` less ``prefix`` (``_take``), over the schemes of the request's server."""
    if prefix is None:
        return uri
    return _take(uri, prefix, _schemes_of(_current_server()))


def _valid(prefix: str) -> str:
    """``prefix``, or a ``ValueError`` when it is not a valid one (GW-3)."""
    if not _PREFIX.fullmatch(prefix):
        raise ValueError(
            f"{prefix[:64]!r} is not a valid prefix: {_INPUTS['Resource-Prefix'].rule}"
        )
    return prefix


def prefix() -> str | None:
    """The current request's prefix, or None: the resolved one (DLV-3)."""
    return _resolved().prefix


# ---- what the server's tools send (GW-10, RES-14) ---------------------------------


class _WriteThePrefix(Middleware):
    """Writes the request's prefix into what the server's tools send (GW-10, RES-14).

    A gateway rewrites the structured fields of a tool result and never its text, so a
    tool that names ``skill://lib/guide/SKILL.md`` or ``mail://inbox/a`` would send the
    model to an address the gateway does not serve. The text of a result, a
    ``ResourceLink``'s ``uri`` and a tool's description are written by GW-5's rule in
    every scheme the server serves, the plugins' and its libraries'. A result's
    ``structured_content`` is never written, and a description is written on a copy,
    never on the registered tool. The text of an error the call answers with is
    written too (GW-17). The first plugin or library adds it (``Plugins.serve_tools``).
    """

    def __init__(self, server: FastMCP) -> None:
        # Weak: the server holds this middleware.
        self._server = weakref.ref(server)

    def _write(self, text: str, prefix: str) -> str:
        return _write(text, prefix, _schemes_of(self._server()))

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        try:
            result = await call_next(context)
        except FastMCPError as exc:
            self._write_error(exc)
            raise
        prefix = _resolved().prefix
        # A task-augmented call answers with a CreateTaskResult: nothing to write yet.
        if not isinstance(result, ToolResult) or prefix is None:
            return result
        content = []
        for block in result.content:
            if isinstance(block, mcp_types.TextContent):
                text = self._write(block.text, prefix)
                block = block.model_copy(update={"text": text})
            elif isinstance(block, mcp_types.ResourceLink):
                uri = self._write(str(block.uri), prefix)
                block = block.model_copy(update={"uri": uri})
            content.append(block)
        return result.model_copy(update={"content": content})

    def _write_error(self, exc: FastMCPError) -> None:
        """Writes the prefix into the text FastMCP answers ``exc`` with (GW-17).

        FastMCP sends ``str(exc)`` as an ``is_error`` result's text, so the text is
        written on the error itself, which keeps its type, cause and traceback as it
        goes on up."""
        prefix = _resolved().prefix
        if prefix is None:
            return
        text = str(exc)
        written = self._write(text, prefix)
        if written != text:
            exc.args = (written,)

    async def on_list_tools(self, context: Any, call_next: Any) -> Any:
        return self.written(await call_next(context))

    def written(self, tools: Any) -> Any:
        """``tools`` with each description written for the request's prefix, on copies;
        ``tools`` as they are without one. kubed-mcp's ``X-MCP-Show`` step writes the
        tools it adds back with it (DLV-22)."""
        prefix = _resolved().prefix
        if prefix is None:
            return tools
        return [
            tool.model_copy(
                update={"description": self._write(tool.description, prefix)}
            )
            if tool.description
            else tool
            for tool in tools
        ]


# ---- incoming addresses (GW-4) -----------------------------------------------------

# The methods besides resources/read that name a plugin address.
_EXTENSION_METHODS = ("skills/get", "rules/get", "resources/directory/read")


@lru_cache(maxsize=128)
def _served(schemes: tuple[str, ...]) -> re.Pattern[str]:
    """An address of one of ``schemes``, in any ASCII case, with or without a prefix
    before it. Group 1 is the scheme as sent."""
    alts = "|".join(map(re.escape, schemes))
    return re.compile(rf"(?:[A-Za-z][A-Za-z0-9+.-]*\+)?(?ai:({alts}))://")


def _plain(uri: str, prefix: str | None, schemes: tuple[str, ...] = SCHEMES) -> str:
    """The address the providers are asked for ``uri``, by GW-4's steps.

    An address of another scheme, of another prefix, or prefixed on a request with
    none, is ``uri`` as sent. One that resolves to nothing, a ``%2F`` in its path
    included, is ``<scheme>://%2F``, an address no provider serves. Dot segments are
    resolved in the path, keeping a query or fragment as sent, ``%2F`` and all.

    A served scheme is read in any ASCII case and written in lowercase before the other
    steps; the prefix is compared as sent (GW-15).
    """
    served = _served(schemes).match(uri)
    if served is None:
        return uri
    name = served[1].lower()
    uri = uri[: served.start(1)] + name + uri[served.end(1) :]
    scheme = f"{name}://"
    nowhere = f"{scheme}%2F"
    # An escaped "/" counts in the path alone, which ends at the first "?" or "#": a
    # query's value may carry one (GW-14).
    if "%2f" in re.split(r"[?#]", uri[served.end() :], maxsplit=1)[0].lower():
        return nowhere
    uri = _take(uri, prefix, schemes)
    if not uri.startswith(scheme):
        return uri
    rest = uri[len(scheme) :]
    # The path ends at the first "?" or "#": what follows is kept as sent.
    cut = next((i for i, c in enumerate(rest) if c in "?#"), len(rest))
    path, tail = rest[:cut], rest[cut:]
    kept: list[str] = []
    for segment in path.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not kept:
                return nowhere
            kept.pop()
        else:
            kept.append(segment)
    # A trailing slash stays: it names no folder (SKL-14), so it is a plain miss.
    slash = "/" if kept and path.endswith("/") else ""
    return scheme + "/".join(kept) + slash + tail


def _as_sent(exc: Exception, passed: str, sent: str) -> Exception | None:
    """``exc``, raised for ``passed``, naming ``sent``; None to raise ``exc`` as is."""
    if isinstance(exc, FolderNotFound):
        return FolderNotFound(sent)
    if isinstance(exc, NotFoundError):
        return NotFoundError(str(exc).replace(passed, sent))
    if isinstance(exc, MCPError):
        data = exc.data
        if isinstance(data, dict) and data.get("uri") == passed:
            data = {**data, "uri": sent}
        return MCPError(
            code=exc.code, message=exc.message.replace(passed, sent), data=data
        )
    return None


def _server_of(context: Any) -> FastMCP | None:
    """The server of a middleware context; None when it has no FastMCP context."""
    return getattr(getattr(context, "fastmcp_context", None), "fastmcp", None)


class _TakeThePrefix(Middleware):
    """Asks every provider for the plain address of what a client sent (GW-4).

    It sits inside ``_PinScope``, so the prefix it takes off is the one the pinned
    build writes, and outside ``NameTheIndex`` and every provider, so none of them
    sees a prefix. A miss names the address as sent. A message with nothing to take
    off goes on as it came. A client's ``resources/read`` was taken at the seam
    already (APP-19), so here it has nothing to take off: a nested read still has.
    """

    async def on_read_resource(self, context: Any, call_next: Any) -> Any:
        sent = str(context.message.uri)

        def ask(passed: str) -> Awaitable[Any]:
            if passed == sent:
                return call_next(context)
            message = context.message.model_copy(update={"uri": passed})
            return call_next(context.copy(message=message))

        return await _taken(sent, ask, _schemes_of(_server_of(context)))

    async def on_request(self, context: Any, call_next: Any) -> Any:
        if context.method not in _EXTENSION_METHODS:
            return await call_next(context)
        # FastMCP hands an extension method its raw params as a dict, and folds back
        # only a Mapping.
        message = context.message
        sent = message.get("uri") if isinstance(message, Mapping) else None
        if not isinstance(sent, str):
            return await call_next(context)

        def ask(passed: str) -> Awaitable[Any]:
            if passed == sent:
                return call_next(context)
            return call_next(context.copy(message={**message, "uri": passed}))

        return await _taken(sent, ask, _schemes_of(_server_of(context)))


async def _taken(
    sent: str,
    ask: Callable[[str], Awaitable[_T]],
    schemes: tuple[str, ...] = SCHEMES,
) -> _T:
    """``ask`` for the plain address of ``sent`` (GW-4): ``sent`` itself when it has
    nothing to take off, and otherwise a miss names the address as sent."""
    passed = _plain(sent, prefix(), schemes)
    if passed == sent:
        return await ask(sent)
    try:
        return await ask(passed)
    except Exception as exc:
        renamed = _as_sent(exc, passed, sent)
        if renamed is None:
            raise
        raise renamed from None
