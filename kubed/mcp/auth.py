"""Auth for a server: the providers, the verifiers and the caller's token.

Re-exported from FastMCP as the same objects, each resolved on first use, so importing
this module loads no FastMCP.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastmcp.server.auth import (
        AccessToken,
        AuthProvider,
        JWTVerifier,
        MultiAuth,
        TokenVerifier,
    )
    from fastmcp.server.dependencies import get_access_token

__all__ = [
    "AccessToken",
    "AuthProvider",
    "JWTVerifier",
    "MultiAuth",
    "TokenVerifier",
    "get_access_token",
]

_LAZY = {
    "AccessToken": "fastmcp.server.auth",
    "AuthProvider": "fastmcp.server.auth",
    "JWTVerifier": "fastmcp.server.auth",
    "MultiAuth": "fastmcp.server.auth",
    "TokenVerifier": "fastmcp.server.auth",
    "get_access_token": "fastmcp.server.dependencies",
}


# Hidden from type checkers, so an unknown name stays an error to them.
if not TYPE_CHECKING:

    def __getattr__(name: str) -> object:
        module = _LAZY.get(name)
        if module is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        value = getattr(import_module(module), name)
        globals()[name] = value
        return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
