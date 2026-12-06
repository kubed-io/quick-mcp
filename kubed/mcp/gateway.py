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
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeVar

from fastmcp.exceptions import NotFoundError
from fastmcp.server.middleware import Middleware

from kubed.mcp.delivery import _INPUTS, _PREFIX, _resolved
from kubed.mcp.skills import FolderNotFound
from mcp.shared.exceptions import MCPError

_T = TypeVar("_T")

SCHEMES = ("skill", "prompt", "agent", "rule")
_SCHEME_ALTS = "|".join(map(re.escape, SCHEMES))


def _target(prefix: str) -> str:
    """The target ``prefix`` names: ``kb+`` is ``kb`` (GW-13)."""
    return prefix[:-1]


def prefixed(text: str, prefix: str | None) -> str:
    """``text`` with each address of a served scheme written in ``prefix``'s form.

    Behind a gateway the form is GW-13's: ``skill://x`` is ``skill://<target>/x``, as
    agentgateway 1.8 lists it, and ``prompt://``, ``agent://`` and ``rule://`` take the
    prefix, ``<prefix>prompt://x``. The pre-1.8 ``<prefix>skill://x`` is rewritten to
    the new form. An address already in either current form is left alone, so the
    result is idempotent, and so is another target's. With no prefix it is ``text``
    itself. A prefix that is not valid is a ``ValueError``.
    """
    if prefix is None:
        return text
    _valid(prefix)
    target = _target(prefix)
    kept = "|".join(re.escape(s) for s in SCHEMES if s != "skill")
    pattern = re.compile(
        r"(?<![A-Za-z0-9+.-])(?:"
        rf"(?P<old>{re.escape(prefix)}skill://)"
        rf"|(?P<kept>{re.escape(prefix)})(?=(?:{kept})://)"
        rf"|(?P<skill>skill://)(?!{re.escape(target)}/)"
        rf"|(?=(?:{kept})://)"
        ")"
    )

    def write(found: re.Match[str]) -> str:
        if found["old"] or found["skill"]:
            return f"skill://{target}/"
        if found["kept"]:
            return found[0]
        return prefix

    return pattern.sub(write, text)


def unprefixed(uri: str, prefix: str | None = None) -> str:
    """``uri`` less ``prefix``, the inverse of ``prefixed`` for one address.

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
        tuple(f"{scheme}://" for scheme in SCHEMES)
    ):
        return uri[len(prefix) :]
    return uri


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


# ---- incoming addresses (GW-4) -----------------------------------------------------

# An address of a served scheme, with or without a prefix before it.
_SERVED = re.compile(rf"(?:[A-Za-z][A-Za-z0-9+.-]*\+)?({_SCHEME_ALTS})://")
# The methods besides resources/read that name a plugin address.
_EXTENSION_METHODS = ("skills/get", "rules/get", "resources/directory/read")


def _plain(uri: str, prefix: str | None) -> str:
    """The address the providers are asked for ``uri``, by GW-4's steps.

    An address of another scheme, of another prefix, or prefixed on a request with
    none, is ``uri`` as sent. One that resolves to nothing is ``<scheme>://%2F``, an
    address no provider serves. Dot segments are resolved in the path, keeping a query
    or fragment as sent.
    """
    served = _SERVED.match(uri)
    if served is None:
        return uri
    scheme = f"{served[1]}://"
    nowhere = f"{scheme}%2F"
    if "%2f" in uri.lower():
        return nowhere
    uri = unprefixed(uri, prefix)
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

        return await _taken(sent, ask)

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

        return await _taken(sent, ask)


async def _taken(sent: str, ask: Callable[[str], Awaitable[_T]]) -> _T:
    """``ask`` for the plain address of ``sent`` (GW-4): ``sent`` itself when it has
    nothing to take off, and otherwise a miss names the address as sent."""
    passed = _plain(sent, prefix())
    if passed == sent:
        return await ask(sent)
    try:
        return await ask(passed)
    except Exception as exc:
        renamed = _as_sent(exc, passed, sent)
        if renamed is None:
            raise
        raise renamed from None
