"""A ``resources/read``'s scopes open at FastMCP's low-level seam (APP-19).

FastMCP's ``read_resource`` asks every provider for a read's address before it builds
its middleware chain, so the lookup runs outside the scopes ``QuickMCP``'s component
middleware opens: it pinned the plugins on its own, outside the request's call slot and
resolution, and was asked for the address with its gateway prefix still on.
``_ReadScopes`` opens them for a ``resources/read`` before that lookup: the call slot
(APP-6), the resolution (DLV-3), the pin (PLUG-51) and the prefix taken off (GW-4), in
that order. The component middleware shares what it finds open. Every other message
goes straight through, as no other method looks anything up before its chain.

It reaches FastMCP's low-level server through ``_mcp_server``, a private name, and
stands right after FastMCP's ``FastMCPServerMiddleware`` in its ``middleware`` list,
not ahead of it: that middleware binds the request context the resolution reads the
HTTP headers through, and opens the seam's span, so a pin that fails here is traced.
The handler, and so FastMCP's lookup, runs inside ``call_next``.

Without that server, its ``middleware`` list, or FastMCP's middleware in it,
``_open_the_seam`` logs one warning and installs nothing: a read is served with the
scopes the component middleware opens, and FastMCP's lookup pins and resolves on its
own.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from .container import _CALL, Container, _Call
from .delivery import _RESOLVED, _resolve_at_the_seam, _Resolver
from .gateway import _schemes_of, _taken
from .plugins import Plugins, _pinned_around

if TYPE_CHECKING:
    from fastmcp import FastMCP

log = logging.getLogger(__name__)

_READ = "resources/read"

# The call slot the seam opened for the request running, until the component
# _CallScope takes it up: a request nested in the read finds None and opens its own.
_SEAM_CALL: ContextVar[_Call | None] = ContextVar("kubed_mcp_seam_call", default=None)


class _ReadScopes:
    """A server middleware: a ``resources/read`` runs inside its call slot,
    resolution and pin, with its address's gateway prefix taken off."""

    def __init__(
        self,
        container: Container,
        resolver: _Resolver,
        plugins: Plugins,
        server: FastMCP | None = None,
    ):
        self._container = container
        self._server = server
        self._resolver = resolver
        self._plugins = plugins

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        params = ctx.params
        if (
            ctx.request_id is None
            or ctx.method != _READ
            or not isinstance(params, Mapping)
            or not isinstance(params.get("uri"), str)
        ):
            return await call_next(ctx)
        uri: str = params["uri"]

        async def ask(passed: str) -> Any:
            if passed == uri:
                return await call_next(ctx)
            asked = dataclasses.replace(ctx, params={**params, "uri": passed})
            return _answered_as_sent(await call_next(asked), passed, uri)

        call = _Call(self._container)
        call_token = _CALL.set(call)
        seam_token = _SEAM_CALL.set(call)
        try:
            # The component _CallScope exits this stack inside the chain; this exit is
            # for a read whose chain never ran, and finds it empty otherwise.
            async with call.stack:
                resolved_token = None
                current = _RESOLVED.get()
                if current is None or current[0] is not self._resolver:
                    resolved = _resolve_at_the_seam(self._resolver, ctx)
                    resolved_token = _RESOLVED.set((self._resolver, resolved))
                try:
                    return await _pinned_around(
                        self._plugins,
                        lambda: _taken(uri, ask, _schemes_of(self._server)),
                    )
                finally:
                    if resolved_token is not None:
                        _RESOLVED.reset(resolved_token)
        finally:
            _SEAM_CALL.reset(seam_token)
            _CALL.reset(call_token)


def _answered_as_sent(result: Any, passed: str, sent: str) -> Any:
    """``result``, a read of ``passed``, with each of its contents naming ``sent``: a
    read answers with the URI the client sent (GW-4)."""
    if isinstance(result, BaseModel):  # as the SDK dumps a result for the wire
        result = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    contents = result.get("contents") if isinstance(result, Mapping) else None
    if not isinstance(contents, list):
        return result
    return {
        **result,
        "contents": [
            {**content, "uri": sent}
            if isinstance(content, Mapping) and content.get("uri") == passed
            else content
            for content in contents
        ],
    }


def _open_the_seam(server: FastMCP, scopes: _ReadScopes) -> None:
    """Put ``scopes`` right after FastMCP's seam in the server's middleware.

    Never raises (APP-19).
    """
    try:
        from fastmcp.server.low_level import FastMCPServerMiddleware

        middleware = server._mcp_server.middleware
        at = next(
            (
                i
                for i, found in enumerate(middleware)
                if isinstance(found, FastMCPServerMiddleware)
            ),
            None,
        )
        if at is None:
            _warn("no FastMCPServerMiddleware")
            return
        middleware.insert(at + 1, scopes)
    except Exception as error:  # noqa: BLE001  # APP-19: logged by type only, never its text
        _warn(type(error).__name__)


def _warn(why: str) -> None:
    log.warning(
        "reads may pin their plugins twice: FastMCP's server has changed (%s)", why
    )
