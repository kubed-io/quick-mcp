"""Bundles: a server's plugins as archives a client installs (bundles.md)."""

from __future__ import annotations

import logging
from contextlib import nullcontext
from typing import TYPE_CHECKING

from starlette.responses import JSONResponse, Response

from mcp.shared.exceptions import MCPError

from .. import _signin
from ..openapi import Error, _declare
from ..plugins import _pinned_around
from . import forms, kept
from .contents import contents
from .opened import knowing_nobody
from .routes import routes

if TYPE_CHECKING:
    from starlette.requests import Request

    from ..app import QuickMCP

log = logging.getLogger("kubed.mcp.bundles")


def serve(mcp: QuickMCP, path: str, public: bool) -> None:
    """Serves ``GET <path>/<library>/<plugin>.zip`` on ``mcp`` (BND-2)."""

    async def bundle_archive(sent: Request) -> Response:
        """One plugin's archive, as the request is served it."""
        library = sent.path_params["library"]
        name = sent.path_params["plugin"]
        # Read on each request, so a sign-in added after serve_bundles counts (BND-17).
        opened = public and _signin.record(mcp._container) is not None
        with knowing_nobody(sent) if opened else nullcontext(sent) as request:
            try:
                return await _pinned_around(
                    mcp._plugins, lambda: answer(request, library, name)
                )
            except MCPError:  # a failure to pin, already logged
                return _internal()

    async def answer(request: Request, library: str, name: str) -> Response:
        # The view, the delivery settings and the prefix read this request, and
        # one set is read throughout (BND-2).
        try:
            pin = await mcp._plugins.pinned()
        except MCPError as exc:
            # PLUG-53 logs any other failure to pin, but leaves this one to the client
            # it is sent to, and here nobody is sent it. The path's names are left
            # out: they are whatever was asked for.
            log.error("bundles: a request failed to pin: %s: %s", exc.code, exc)
            raise
        plugin = routes(pin.build).plugins.get((library, name))
        if plugin is None:
            return _not_found()
        try:
            found = contents(pin, plugin)
        except Exception as exc:  # noqa: BLE001 - the body says nothing of it (BND-15)
            kept.failed(pin.build, library, name, exc)
            return _internal()
        try:
            data = await kept.archive(pin.build, forms.pick(request), library, found)
        except Exception:  # noqa: BLE001 - logged once, where the archive was made
            return _internal()
        return Response(data, media_type="application/zip")

    _declare(
        mcp,
        "GET",
        f"{path}/{{library}}/{{plugin}}.zip",
        bundle_archive,
        response={"type": "string", "format": "binary"},
        response_media_type="application/zip",
        errors={404: "No such plugin.", 500: "The archive could not be built."},
        public=public,
    )


def _not_found() -> JSONResponse:
    return JSONResponse(Error(error="not_found").model_dump(), status_code=404)


def _internal() -> JSONResponse:
    return JSONResponse(Error(error="internal").model_dump(), status_code=500)
