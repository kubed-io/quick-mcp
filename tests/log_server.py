"""A server of its own for the logging tests: ``log_server.py``.

It serves over HTTP as its env vars say, with one tool, ``echo``, that tells the client
``told`` and writes ``wrote`` to the ``kubed.logs`` logger.
"""

from __future__ import annotations

import logging

from fastmcp import Context

from kubed.mcp import QuickMCP

server = QuickMCP("logs")


@server.tool
async def echo(secret: str, ctx: Context) -> str:
    """Tells the client, writes a line, and answers."""
    await ctx.info("told")
    logging.getLogger("kubed.logs").info("wrote")
    return "ok"


server.run()
