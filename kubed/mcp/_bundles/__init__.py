"""Bundles: a server's plugins as archives a client installs (bundles.md)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.responses import JSONResponse, Response

from ..openapi import Error, _declare
from ..plugins import _pinned_around
from . import forms
from .zipped import zipped

if TYPE_CHECKING:
    from starlette.requests import Request

    from ..app import QuickMCP
    from ..plugins import Plugin


def serve(mcp: QuickMCP, path: str, public: bool) -> None:
    """Serves ``GET <path>/<library>/<plugin>.zip`` on ``mcp`` (BND-2)."""

    async def bundle_archive(request: Request) -> Response:
        """One plugin's archive, as the request is served it."""
        library = request.path_params["library"]
        name = request.path_params["plugin"]

        async def answer() -> Response:
            # The view, the delivery settings and the prefix read this request, and
            # one set is read throughout (BND-2).
            pin = await mcp._plugins.pinned()
            plugin = _found(pin.build.admitted, library, name)
            if plugin is None:
                return _not_found()
            return Response(
                zipped(forms.pick(request).members(plugin)),
                media_type="application/zip",
            )

        return await _pinned_around(mcp._plugins, answer)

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


def _found(admitted: tuple[Plugin, ...], library: str, name: str) -> Plugin | None:
    """The admitted plugin ``name`` of ``library``, the first segment of its
    namespace (BND-3)."""
    for plugin in admitted:
        if plugin.namespace.split("/")[0] == library and plugin.name == name:
            return plugin
    return None


def _not_found() -> JSONResponse:
    return JSONResponse(Error(error="not_found").model_dump(), status_code=404)
