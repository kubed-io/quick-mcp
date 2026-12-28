"""Each archive made once for its build, and kept with it (BND-16)."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import anyio

from .contents import ArchiveFailed
from .zipped import zipped

if TYPE_CHECKING:
    from ..plugins import View, _Build
    from .contents import Contents
    from .extra import Extras
    from .forms import Form

log = logging.getLogger("kubed.mcp.bundles")


@dataclass(frozen=True)
class Archive:
    """An archive's bytes and their SHA-256, as 64 lowercase hex digits."""

    data: bytes
    sha256: str


@dataclass
class _Flight:
    """One archive, being made or made: every request for it awaits ``done``."""

    done: anyio.Event
    data: Archive | None = None
    error: Exception | None = None


def failed(build: _Build, library: str, plugin: str, error: Exception) -> None:
    """Logs that ``plugin``'s archive could not be built (BND-15). An ``ArchiveFailed``
    is ``build``'s own and lasts as long as it does, so it is logged once for it."""
    expected = isinstance(error, ArchiveFailed)
    if expected:
        mark = ("bundles", "failed", library, plugin, str(error))
        if mark in build.kept:
            return
        build.kept[mark] = True
    log.error(
        "bundles: archive %s/%s.zip failed: %s",
        library,
        plugin,
        error if expected else f"{type(error).__name__}: {error}",
        exc_info=None if expected else error,
    )


def _packed(form: Form, contents: Contents) -> Archive:
    data = zipped(form.members(contents))
    return Archive(data, hashlib.sha256(data).hexdigest())


async def archive(
    build: _Build,
    form: Form,
    library: str,
    contents: Contents,
    view: View,
    extras: Extras | None,
) -> Archive:
    """``contents`` in ``form``, with what ``extras`` reads for ``view``, made once for
    ``build`` and ``extras``. A failure is raised to every request waiting for it, and
    not kept."""
    key = ("bundles", form.name, library, contents.plugin.name, extras)
    flight = build.kept.get(key)
    if flight is None:
        # Nothing awaits between the read above and this insert, which is what keeps
        # it one flight per key.
        flight = build.kept[key] = _Flight(anyio.Event())
        try:
            made = contents
            if extras is not None:
                # Read on the event loop, where the request is, once for all waiting.
                made = replace(contents, extra=await extras.read(made.plugin, view))
            flight.data = await anyio.to_thread.run_sync(lambda: _packed(form, made))
        except Exception as exc:  # noqa: BLE001 - every waiter is answered with it
            flight.error = exc
            failed(build, library, contents.plugin.name, exc)
        finally:
            if flight.data is None:
                del build.kept[key]
            flight.done.set()
    else:
        await flight.done.wait()
    if flight.error is not None:
        raise flight.error
    if flight.data is None:  # its maker was cancelled: make it again
        return await archive(build, form, library, contents, view, extras)
    return flight.data
