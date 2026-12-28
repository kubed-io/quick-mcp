"""An opened bundle route's request: the one sent, less who sent it (BND-17)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from fastmcp.server.http import _current_http_request
from starlette.requests import Request

from mcp.server.auth.middleware.auth_context import auth_context_var

from ..plugins import _KNOWS_NOBODY


@contextmanager
def knowing_nobody(request: Request) -> Iterator[Request]:
    """``request`` with no principal and no ``Authorization`` header, as every
    ``get_http_request()`` returns it while the block runs, and no access token for
    ``get_access_token()``, which falls back to the SDK's when the request has none.
    A build pinned while it runs is kept apart from every other request's."""
    scope = {k: v for k, v in request.scope.items() if k not in ("user", "auth")}
    scope["headers"] = [
        (name, value)
        for name, value in request.scope["headers"]
        if name.lower() != b"authorization"
    ]
    nobody = Request(scope, request.receive)
    # FastMCP 4.2.11 keeps the request get_http_request() returns here, a private
    # name: test_fastmcp_still_keeps_the_request_where_we_swap_it fails if it moves.
    token = _current_http_request.set(nobody)
    user = auth_context_var.set(None)
    apart = _KNOWS_NOBODY.set(True)
    try:
        yield nobody
    finally:
        _KNOWS_NOBODY.reset(apart)
        auth_context_var.reset(user)
        _current_http_request.reset(token)
