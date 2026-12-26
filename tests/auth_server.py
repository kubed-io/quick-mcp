"""A stdio server for the sign-in tests: ``auth_server.py``.

It signs in with ``TokenAuth`` as its env vars say, and has one tool, ``whoami``,
that tells the client the subject of its caller.
"""

from __future__ import annotations

from kubed.mcp import Inject, QuickMCP
from kubed.mcp.auth import Principal, TokenAuth

server = QuickMCP("t", components=[TokenAuth()])


@server.tool
def whoami(who: Inject[Principal]) -> str:
    """The subject of the caller."""
    return who.subject


if __name__ == "__main__":
    server.run()
