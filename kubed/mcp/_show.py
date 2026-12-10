"""``X-MCP-Show``: the tools a request names, listed whatever the client can take
(DLV-22, DLV-23).

``_Show`` sits inside kubed-mcp's request scopes and outside every middleware a server
adds, so it sees ``tools/list`` as every filter left it. It adds back each named tool
the request may call, and never hides one.
"""

from __future__ import annotations

import logging
import weakref
from collections.abc import Sequence
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware
from fastmcp.server.middleware.authorization import AuthMiddleware
from fastmcp.tools import Tool

from . import gateway
from .delivery import _resolved
from .request import _warn_once

log = logging.getLogger("kubed.mcp.delivery")


class _Show(Middleware):
    """Adds back to ``tools/list`` each tool ``X-MCP-Show`` names that a filter took
    out, after the listing, in the order named (DLV-22)."""

    def __init__(self, server: FastMCP) -> None:
        # Weak: the server holds this middleware.
        self._server = weakref.ref(server)

    async def on_list_tools(self, context: Any, call_next: Any) -> Any:
        tools = await call_next(context)
        listed = {tool.name for tool in tools}
        missing = [name for name in _resolved().show if name not in listed]
        server = self._server()
        if not missing or server is None:
            return tools
        added = await _callable(server, missing)
        writer = next(
            (m for m in server.middleware if isinstance(m, gateway._WriteThePrefix)),
            None,
        )
        if writer is not None:
            added = writer.written(added)
        return [*tools, *added]


async def _callable(server: FastMCP, names: Sequence[str]) -> list[Tool]:
    """The tools of ``names`` the request may call, as the server serves them (DLV-23).

    A tool is the one the providers list, every version of it, or, when a provider
    withholds it from its listing, the one ``get_tool`` finds for a call. Both apply
    visibility and the tool's own ``auth``; every ``AuthMiddleware`` must allow it too.
    A name with no such tool is warned once, never saying why.
    """
    served: dict[str, list[Tool]] = {}
    for tool in await server.list_tools(run_middleware=False):
        served.setdefault(tool.name, []).append(tool)
    guards = [m for m in server.middleware if isinstance(m, AuthMiddleware)]
    added: list[Tool] = []
    for name in names:
        found = served.get(name)
        if found is None:
            tool = await server.get_tool(name)
            found = [] if tool is None else [tool]
        found = [tool for tool in found if await _allowed(tool, guards)]
        if found:
            added += found
        elif _warn_once("show", name):
            log.warning(
                "show names %r, which this server does not serve to this request: "
                "it is ignored",
                name[:64],
            )
    return added


async def _allowed(tool: Tool, guards: Sequence[AuthMiddleware]) -> bool:
    """Whether every ``AuthMiddleware`` lists ``tool``, as it would refuse its call."""
    for guard in guards:
        if not await guard.allows(tool):
            return False
    return True
