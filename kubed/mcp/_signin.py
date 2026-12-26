"""The server's sign-in: the token verifier and the record its components share.

Private, and free to import FastMCP: ``kubed.mcp.auth`` imports it inside a function.
"""

from __future__ import annotations

import hmac
import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_http_request
from pydantic import Field, SecretStr
from starlette.responses import JSONResponse

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser

from .auth import Principal
from .container import SERVING
from .inject import _locate
from .openapi import Error

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

    from .app import QuickMCP
    from .components import Component
    from .container import Container

ANONYMOUS = Principal("anonymous", "anonymous")
ADMIN = Principal("token", "admin")

NO_SIGN_IN = (
    "Principal is not registered with this QuickMCP: pass kubed.mcp.auth.TokenAuth() "
    "or OidcAuth() in components="
)


class _Signed(AccessToken):
    """What the verifier hands FastMCP: the access token, carrying who signed in."""

    # The bearer is a secret: out of every repr.
    token: str = Field(repr=False)
    principal: Principal


class _TokenVerifier(TokenVerifier):
    def __init__(self, token: SecretStr) -> None:
        super().__init__()
        self._token = token

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    async def verify_token(self, token: str) -> _Signed | None:
        if not token.isascii():
            return None
        expected = self._token.get_secret_value().encode()
        if not hmac.compare_digest(token.encode(), expected):
            return None
        return _Signed(
            token=token,
            client_id=ADMIN.subject,
            scopes=[],
            expires_at=None,
            subject=ADMIN.subject,
            claims={"sub": ADMIN.subject},
            principal=ADMIN,
        )


@dataclass
class _SignIn:
    """The sign-in kinds a server has set, and the components that joined, in order.

    ``joined`` is every kind a component joined, set or not; ``kinds`` only those set.
    """

    kinds: set[str] = field(default_factory=set)
    components: list[Component] = field(default_factory=list)
    joined: set[str] = field(default_factory=set)
    verifiers: list[TokenVerifier] = field(default_factory=list)


_RECORDS: weakref.WeakKeyDictionary[Container, _SignIn] = weakref.WeakKeyDictionary()


def record(container: Container) -> _SignIn | None:
    return _RECORDS.get(container)


def join(
    mcp: QuickMCP, component: Component, kind: str, verifier: TokenVerifier | None
) -> None:
    """Add ``component`` to the server's record; its verifier becomes ``mcp.auth``."""
    name = type(component).__name__
    found = _RECORDS.get(mcp._container)
    if found is not None and kind in found.joined:
        joined = ", ".join(type(c).__name__ for c in found.components)
        raise ValueError(f"{name} is a second {kind} sign-in, beside {joined}")
    if (
        verifier is not None
        and mcp.auth is not None
        and (found is None or not any(mcp.auth is v for v in found.verifiers))
    ):
        raise ValueError(
            f"{name} is set, but mcp.auth is already a {type(mcp.auth).__name__}"
        )
    if found is None:
        found = _RECORDS[mcp._container] = _SignIn()
    found.components.append(component)
    found.joined.add(kind)
    if verifier is not None:
        found.kinds.add(kind)
        found.verifiers.append(verifier)
        mcp.auth = verifier


def _live_request() -> Request | None:
    """The HTTP request being served, or None off HTTP (stdio, the in-memory client)."""
    try:
        return get_http_request()
    except RuntimeError:
        return None


def _server_of(request: Request | None) -> Any:
    """The FastMCP server whose HTTP app is serving ``request``: FastMCP puts it on the
    state of every HTTP app it builds."""
    app = None if request is None else request.scope.get("app")
    return getattr(getattr(app, "state", None), "fastmcp_server", None)


def _find_container(request: Request | None) -> tuple[Container, bool]:
    """The serving server's container, and whether a ``work`` function is serving.

    A call finds it as ``lookup()`` does; a route's handler through its request.
    """
    try:
        return _locate()
    except RuntimeError:
        server = _server_of(request)
        container = None if server is None else SERVING.get(server)
        if container is None:
            raise RuntimeError(
                "principal() reads the caller only in a request to a QuickMCP"
            ) from None
        return container, False


def current() -> Principal | None:
    """The caller of what is being served: None where the server checks HTTP callers
    and this one didn't get in, or in a ``work`` function, which runs for no caller."""
    request = _live_request()
    container, outside = _find_container(request)
    if record(container) is None:
        raise LookupError(NO_SIGN_IN)
    if outside:
        return None
    if request is None:
        # Off HTTP nothing is checked, and every call is the anonymous principal.
        # Task 7: a task's worker reads the principal its request carried, here.
        return ANONYMOUS
    server = _server_of(request)
    if server is not None and server.auth is None:
        return ANONYMOUS  # nothing checks this server's HTTP callers
    # Whoever set the server's auth, only a caller our sign-in let in has a principal.
    user = request.scope.get("user")
    if isinstance(user, AuthenticatedUser) and isinstance(user.access_token, _Signed):
        return user.access_token.principal
    return None


def refused(mcp: QuickMCP, request: Request) -> Response | None:
    """The ``401`` for a request to a checked route whose bearer didn't get in, or None
    when the route may run: with no sign-in, or no HTTP auth, nothing is checked."""
    if record(mcp._container) is None or mcp.auth is None:
        return None
    # As /mcp checks it: FastMCP's auth middleware sets the user a bearer gets in as.
    if isinstance(request.scope.get("user"), AuthenticatedUser):
        return None
    return JSONResponse(
        Error(error="unauthorized").model_dump(),
        status_code=401,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def injected() -> Principal:
    """``Inject[Principal]``: the caller, or a LookupError where there is none."""
    found = current()
    if found is None:
        raise LookupError("this call has no principal: no caller signed in to make it")
    return found
