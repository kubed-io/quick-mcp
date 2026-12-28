"""Bundles: a server's plugins as archives a client installs (bundles.md)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import nullcontext
from typing import TYPE_CHECKING

from starlette.responses import JSONResponse, Response

from mcp.shared.exceptions import MCPError

from .. import _signin
from ..openapi import Error, _declare
from ..plugins import _pinned_around
from . import address, forms, kept, marketplace
from .contents import contents
from .extra import Extras
from .opened import knowing_nobody
from .routes import routes

if TYPE_CHECKING:
    from starlette.requests import Request

    from ..app import QuickMCP
    from ..plugins import Plugin, View, _Pin

log = logging.getLogger("kubed.mcp.bundles")


def serve(
    mcp: QuickMCP,
    path: str,
    public: bool,
    owner: Mapping[str, str] | None,
    extra_files: Callable[[Plugin, View], Iterable[tuple[str, str]]] | None,
) -> None:
    """Serves ``GET <path>/<library>/<plugin>.zip`` and
    ``GET <path>/<library>/.claude-plugin/marketplace.json`` on ``mcp`` (BND-2)."""
    owner = {"name": mcp.server.name} if owner is None else owner
    extras = None if extra_files is None else Extras(mcp.server, extra_files)

    async def pinned_for(
        sent: Request, answer: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """``answer`` of the request both routes read, inside one pin."""
        # Read on each request, so a sign-in added after serve_bundles counts (BND-17).
        opened = public and _signin.record(mcp._container) is not None
        with knowing_nobody(sent) if opened else nullcontext(sent) as request:
            try:
                return await _pinned_around(mcp._plugins, lambda: answer(request))
            except MCPError:  # a failure to pin, already logged
                return _internal()

    async def pin() -> _Pin:
        # The view, the delivery settings and the prefix read the request, and
        # one set is read throughout (BND-2).
        try:
            return await mcp._plugins.pinned()
        except MCPError as exc:
            # PLUG-53 logs any other failure to pin, but leaves this one to the client
            # it is sent to, and here nobody is sent it. The path's names are left
            # out: they are whatever was asked for.
            log.error("bundles: a request failed to pin: %s: %s", exc.code, exc)
            raise

    async def bundle_archive(sent: Request) -> Response:
        """One plugin's archive, as the request is served it."""

        async def answer(request: Request) -> Response:
            found = await pin()
            library = request.path_params["library"]
            name = request.path_params["plugin"]
            plugin = routes(found.build).plugins.get((library, name))
            if plugin is None:
                return _not_found()
            archive = await _made(found, request, library, plugin, extras)
            if archive is None:
                return _internal()
            return Response(archive.data, media_type="application/zip")

        return await pinned_for(sent, answer)

    async def bundle_marketplace(sent: Request) -> Response:
        """A library's marketplace, as the request is served it."""
        try:
            at = address.of(sent, path)
        except address.BadAddress as exc:
            return _bad_request(str(exc))

        async def answer(request: Request) -> Response:
            found = await pin()
            library = request.path_params["library"]
            bundles = routes(found.build).of(library)
            if not bundles:
                return _not_found()
            entries = []
            # One after another: what is made is kept for a client that gave up.
            for plugin in bundles:
                archive = await _made(found, request, library, plugin, extras)
                if archive is None:
                    continue
                url = at.archive(library, plugin.name)
                entries.append(marketplace.entry(plugin, archive, url))
            # It holds addresses taken from the request, so no cache keeps it.
            return JSONResponse(
                marketplace.document(library, owner, entries),
                headers={"Cache-Control": "no-store"},
            )

        return await pinned_for(sent, answer)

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
    _declare(
        mcp,
        "GET",
        f"{path}/{{library}}/.claude-plugin/marketplace.json",
        bundle_marketplace,
        response={"type": "object"},
        errors={
            400: "A header the address is built from is malformed.",
            404: "No such library.",
            500: "The marketplace could not be built.",
        },
        public=public,
    )


async def _made(
    pin: _Pin,
    request: Request,
    library: str,
    plugin: Plugin,
    extras: Extras | None,
) -> kept.Archive | None:
    """``plugin``'s archive, kept with ``pin``'s build, or None when it failed, which
    is logged."""
    try:
        found = contents(pin, plugin)
    except Exception as exc:  # noqa: BLE001 - the body says nothing of it (BND-15)
        kept.failed(pin.build, library, plugin.name, exc)
        return None
    try:
        form = forms.pick(request)
        return await kept.archive(pin.build, form, library, found, pin.view, extras)
    except Exception:  # noqa: BLE001 - logged once, where the archive was made
        return None


def _bad_request(detail: str) -> JSONResponse:
    body = Error(error="bad_request", detail=detail)
    return JSONResponse(body.model_dump(), status_code=400)


def _not_found() -> JSONResponse:
    return JSONResponse(Error(error="not_found").model_dump(), status_code=404)


def _internal() -> JSONResponse:
    return JSONResponse(Error(error="internal").model_dump(), status_code=500)
