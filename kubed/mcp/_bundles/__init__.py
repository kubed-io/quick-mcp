"""Bundles: a server's plugins as archives a client installs (bundles.md)."""

from __future__ import annotations

from contextlib import nullcontext
from typing import TYPE_CHECKING

from starlette.responses import JSONResponse, Response

from .. import _signin
from ..openapi import Error, _declare
from ..plugins import _pinned_around
from . import forms
from .contents import contents
from .opened import knowing_nobody
from .routes import routes
from .zipped import zipped

if TYPE_CHECKING:
    from starlette.requests import Request

    from ..app import QuickMCP


def serve(mcp: QuickMCP, path: str, public: bool) -> None:
    """Serves ``GET <path>/<library>/<plugin>.zip`` on ``mcp`` (BND-2)."""

    async def bundle_archive(sent: Request) -> Response:
        """One plugin's archive, as the request is served it."""
        library = sent.path_params["library"]
        name = sent.path_params["plugin"]
        # Read on each request, so a sign-in added after serve_bundles counts (BND-17).
        opened = public and _signin.record(mcp._container) is not None
        with knowing_nobody(sent) if opened else nullcontext(sent) as request:
            return await _pinned_around(
                mcp._plugins, lambda: answer(request, library, name)
            )

    async def answer(request: Request, library: str, name: str) -> Response:
        # The view, the delivery settings and the prefix read this request, and
        # one set is read throughout (BND-2).
        pin = await mcp._plugins.pinned()
        plugin = routes(pin.build).plugins.get((library, name))
        if plugin is None:
            return _not_found()
        return Response(
            zipped(forms.pick(request).members(contents(pin, plugin))),
            media_type="application/zip",
        )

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
