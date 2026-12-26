"""The values an HTTP tool call carries to a task's worker (TSK-6, AUTH-12)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import Middleware

from mcp.shared.exceptions import MCPError

from .protocol import INTERNAL_ERROR

if TYPE_CHECKING:
    from starlette.requests import Request

# TSK-6's log lines: the carry is the tasks component's argument.
_log = logging.getLogger("kubed.mcp.tasks")

# The name the sign-in components carry the caller under; no other carry writes it.
SIGNED_IN = "x-kubed-principal"


class _Carry(Middleware):
    """Writes ``carry``'s values into each HTTP tool call's headers (TSK-6).

    FastMCP snapshots a request's headers for a task's worker after this runs, so the
    worker reads what ``carry`` resolved and never what the client sent under that name.
    Only the sign-in's own carry (``own=True``) may return ``SIGNED_IN``.
    """

    def __init__(
        self,
        carry: Callable[[Request], Mapping[str, str | None]],
        *,
        own: bool = False,
    ) -> None:
        self._carry = carry
        self._own = own

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        try:
            request = get_http_request()
        except RuntimeError:  # not HTTP: nothing to carry
            return await call_next(context)
        try:
            self._write(request)
        except Exception as error:  # noqa: BLE001  # any carry fault fails the call
            # The type only: the text may carry what the request held.
            _log.error(
                "tasks: carry raised %s for tool %r",
                type(error).__name__,
                context.message.name,
            )
            raise MCPError(
                INTERNAL_ERROR, "the request's carried values failed"
            ) from None
        return await call_next(context)

    def _write(self, request: Request) -> None:
        values: dict[bytes, bytes | None] = {}
        for name, value in self._carry(request).items():
            if not isinstance(name, str) or not (
                value is None or isinstance(value, str)
            ):
                raise TypeError("a carried name and value are str")
            if not self._own and name.lower() == SIGNED_IN:
                raise ValueError("only the sign-in carries the caller")
            values[name.lower().encode("latin-1")] = (
                None if value is None else value.encode("latin-1")
            )
        # Starlette's Headers reads this list, cached: edited in place.
        headers = request.scope["headers"]
        headers[:] = [(k, v) for k, v in headers if k.lower() not in values]
        headers.extend((k, v) for k, v in values.items() if v is not None)
        # Starlette's Request caches its Headers; a middleware ahead of this one that
        # built its own Request over the scope rebinds the list above. FastMCP's
        # snapshot reads this request's cache, so rebuild it from the scope.
        request.__dict__.pop("_headers", None)
