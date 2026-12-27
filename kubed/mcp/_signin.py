"""The server's sign-in: the token verifier and the record its components share.

Private, and free to import FastMCP: ``kubed.mcp.auth`` imports it inside a function.
"""

from __future__ import annotations

import functools
import hmac
import json
import logging
import weakref
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from fastmcp.server.auth import AccessToken, AuthProvider, MultiAuth, TokenVerifier
from fastmcp.server.dependencies import get_http_headers, get_http_request
from pydantic import Field, SecretStr
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.websockets import WebSocket

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser

from ._carry import SIGNED_IN, _Carry
from ._config import ConfigError
from .auth import Principal
from .container import SERVING
from .inject import _locate
from .openapi import Error

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.types import ASGIApp, Receive, Scope, Send

    from .app import QuickMCP
    from .components import Component
    from .container import Container

log = logging.getLogger("kubed.mcp.auth")

ANONYMOUS = Principal("anonymous", "anonymous")
ADMIN = Principal("token", "admin")

# The order the start line names the kinds set in.
_KINDS = ("token", "oidc")

_ENCODED_ORDER = ("kind", "subject", "username", "roles")
_ENCODED = set(_ENCODED_ORDER)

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
        try:
            expected = self._token.get_secret_value().encode()
        except ConfigError:
            # A token behind a reference that fails lets nobody in on it, and
            # MultiAuth goes on to OIDC (AUTH-5, CFG-28).
            return None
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

    ``joined`` is every kind a component joined, set or not; ``verifiers`` only those
    set, by kind. ``provider`` is what they made ``mcp.auth``.
    """

    components: list[Component] = field(default_factory=list)
    joined: set[str] = field(default_factory=set)
    verifiers: dict[str, TokenVerifier] = field(default_factory=dict)
    provider: AuthProvider | None = None


_RECORDS: weakref.WeakKeyDictionary[Container, _SignIn] = weakref.WeakKeyDictionary()


def record(container: Container) -> _SignIn | None:
    return _RECORDS.get(container)


def join(
    mcp: QuickMCP, component: Component, kind: str, verifier: TokenVerifier | None
) -> None:
    """Add ``component`` to the server's record. Its verifier becomes ``mcp.auth``,
    or joins the other kind's in one ``MultiAuth``, the token's first (AUTH-5)."""
    name = type(component).__name__
    found = _RECORDS.get(mcp._container)
    if found is not None and kind in found.joined:
        joined = ", ".join(type(c).__name__ for c in found.components)
        raise ValueError(f"{name} is a second {kind} sign-in, beside {joined}")
    if (
        verifier is not None
        and mcp.auth is not None
        and (found is None or mcp.auth is not found.provider)
    ):
        raise ValueError(
            f"{name} is set, but mcp.auth is already a {type(mcp.auth).__name__}"
        )
    if found is None:
        found = _RECORDS[mcp._container] = _SignIn()
        # Each HTTP tool call carries its caller to a task's worker (AUTH-12).
        mcp.add_middleware(_Carry(_carried, own=True))
    found.components.append(component)
    found.joined.add(kind)
    if verifier is not None:
        found.verifiers[kind] = verifier
        ordered = {k: found.verifiers[k] for k in _KINDS if k in found.verifiers}
        found.provider = mcp.auth = (
            verifier if len(ordered) == 1 else MultiAuth(verifiers=ordered)
        )


def started(mcp: QuickMCP, component: Component) -> None:
    """Logs the start line when ``component`` is the first sign-in to start: which
    kinds are on, and nothing more (AUTH-15)."""
    found = record(mcp._container)
    if found is None or not found.components or found.components[0] is not component:
        return
    if not mcp._over_http:
        line = "auth: none on stdio"
    elif found.verifiers:
        line = "auth: " + ", ".join(k for k in _KINDS if k in found.verifiers)
    else:
        line = "auth: none, every caller is admin"
    log.info("%s", line)


def encode(principal: Principal) -> str:
    """The principal as a task carries it: ASCII JSON, so it holds any subject."""
    return json.dumps(
        {
            "kind": principal.kind,
            "subject": principal.subject,
            "username": principal.username,
            "roles": list(principal.roles),
        },
        ensure_ascii=True,
    )


def decode(value: str) -> Principal | None:
    """The principal ``encode`` wrote, or None for anything that isn't one."""
    try:
        found = json.loads(value)
    except (ValueError, RecursionError):
        return None
    if not isinstance(found, dict) or set(found) != _ENCODED:
        return None
    kind, subject, username, roles = (found[key] for key in _ENCODED_ORDER)
    if not (
        isinstance(kind, str)
        and isinstance(subject, str)
        and (username is None or isinstance(username, str))
        and isinstance(roles, list)
        and all(isinstance(role, str) for role in roles)
    ):
        return None
    try:
        return Principal(kind, subject, username, tuple(roles))  # type: ignore[arg-type]
    except ValueError:
        return None


# The WebSocket whose endpoint is running, which FastMCP's HTTP request isn't.
_SOCKET: ContextVar[HTTPConnection | None] = ContextVar("_SOCKET", default=None)


class Handshake:
    """Starlette route middleware on every WebSocket ``websocket_route`` serves: it
    refuses a handshake ``refused`` refuses, unless the WebSocket is public, and puts
    the WebSocket where ``principal()`` finds it while the endpoint runs (AUTH-16)."""

    def __init__(self, app: ASGIApp, mcp: QuickMCP, public: bool) -> None:
        self.app = app
        self.mcp = mcp
        self.public = public

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        websocket = WebSocket(scope, receive, send)
        denied = None if self.public else refused(self.mcp, websocket)
        if denied is not None:
            if "websocket.http.response" in (scope.get("extensions") or {}):
                await websocket.send_denial_response(denied)
            else:
                # Closed before accept: the ASGI server answers the handshake 403.
                await websocket.close()
            return
        reset = _SOCKET.set(websocket)
        try:
            await self.app(scope, receive, send)
        finally:
            _SOCKET.reset(reset)


def _live_request() -> HTTPConnection | None:
    """The HTTP request being served, else the WebSocket being served, or None off
    HTTP (stdio, the in-memory client)."""
    try:
        return get_http_request()
    except RuntimeError:
        return _SOCKET.get()


def _server_of(request: HTTPConnection | None) -> Any:
    """The FastMCP server whose HTTP app is serving ``request``: FastMCP puts it on the
    state of every HTTP app it builds."""
    app = None if request is None else request.scope.get("app")
    return getattr(getattr(app, "state", None), "fastmcp_server", None)


def _find_container(request: HTTPConnection | None) -> tuple[Container, bool]:
    """The serving server's container, and whether it was found outside any call: in
    a ``work`` function, or in a ``task=True`` tool's worker (where FastMCP sets no
    ``Context`` unless the tool takes one).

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
    and this one didn't get in, in a task's worker whose call carried none, or in a
    ``work`` function, which runs for no caller."""
    request = _live_request()
    container, outside = _find_container(request)
    if record(container) is None:
        raise LookupError(NO_SIGN_IN)
    if request is None:
        return _off_request(outside)
    server = _server_of(request)
    if server is not None and server.auth is None:
        return ANONYMOUS  # nothing checks this server's HTTP callers
    # Whoever set the server's auth, only a caller our sign-in let in has a principal.
    user = request.scope.get("user")
    if isinstance(user, AuthenticatedUser) and isinstance(user.access_token, _Signed):
        return user.access_token.principal
    return None


@functools.cache
def _task_context() -> Callable[[], Any] | None:
    try:
        from fastmcp_tasks.context import get_task_context
    except ImportError:  # no tasks extra, so no worker
        return None
    return get_task_context


def _running_task() -> Any:
    """The ``task=True`` tool's task this worker runs, or None. A ``work`` function's
    isn't FastMCP's task, and FastMCP restores no snapshot for it; ``_locate`` tells
    neither from the other, as FastMCP sets no ``Context`` in a worker."""
    found = _task_context()
    return None if found is None else found()


def _off_request(outside: bool) -> Principal | None:
    """The caller where no HTTP request is live: a task's worker, a ``work``
    function, or a call off HTTP (stdio, or through an in-memory client)."""
    task = _running_task()
    if task is None:
        # A work function runs for no caller; off HTTP every call is anonymous.
        return None if outside else ANONYMOUS
    # The snapshot's headers: non-empty only in the worker of an HTTP call.
    carried = get_http_headers(include_all=True)
    if not carried:
        # No headers: a call with no token behind it (off HTTP, or over HTTP with
        # nothing set) is anonymous. With a token, the snapshot was lost (expired, or
        # unreadable), and FastMCP runs the task anyway: none, never the admin.
        return ANONYMOUS if task.task_scope is None else None
    # Only the carried value, never the token: none carried, or none that decodes,
    # leaves the worker with none, never the anonymous admin.
    value = carried.get(SIGNED_IN)
    return None if value is None else decode(value)


def _carried(request: Request) -> dict[str, str | None]:
    """The sign-in's own carry: the caller, or None to drop what the client sent."""
    found = current()  # reads the live request itself, as principal() does
    return {SIGNED_IN: None if found is None else encode(found)}


def refused(mcp: QuickMCP, request: HTTPConnection) -> Response | None:
    """The ``401`` for a request to a checked route, or a checked WebSocket's handshake,
    whose bearer didn't get in, or None when it may run: with no sign-in, or no HTTP
    auth, nothing is checked."""
    if record(mcp._container) is None or mcp.auth is None:
        return None
    # As /mcp checks it: FastMCP's auth middleware sets the user a bearer gets in as,
    # and the SDK's then refuses one without each of the provider's required scopes.
    granted = getattr(request.scope.get("auth"), "scopes", None) or ()
    if isinstance(request.scope.get("user"), AuthenticatedUser) and all(
        needed in granted for needed in mcp.auth.required_scopes or ()
    ):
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
