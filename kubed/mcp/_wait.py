"""A read that waits: the ``?wait=`` query, its durations and the wait (RES-16 to 21).

The library layer reads the query and races the library's awaitable against the clock
and the server's stop; the library says only what a change is. This module imports no
FastMCP.
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING

import anyio

if TYPE_CHECKING:
    from collections.abc import Awaitable

__all__ = ["WAIT_SOURCE", "duration", "unshared", "until", "wait_value"]

WAIT_SOURCE = "query parameter wait"

# ASCII digits only, and at most 10 of them, as DLV-4 bounds max (Python's \d and int()
# take any script's digits, and int() refuses past 4300 of them).
_DURATION = re.compile(r"([0-9]{1,10})(ms|s|m)?")


def duration(value: str) -> float | None:
    """The seconds ``value`` names, ``0.0`` for no wait; None for anything that is not a
    whole number then ``ms``, ``s`` or ``m``, or a bare whole number of seconds."""
    found = _DURATION.fullmatch(value)
    if found is None:
        return None
    number, unit = int(found[1]), found[2]
    if unit == "ms":
        return number / 1000
    return float(number * 60 if unit == "m" else number)


def wait_value(query: str) -> str | None:
    """The value of the first ``wait=`` of ``query`` (its fragment already removed), as
    sent; None when it holds anything else, an empty or a nameless part included."""
    found: str | None = None
    for part in query.split("&"):
        name, equals, value = part.partition("=")
        if name != "wait" or not equals:
            return None
        if found is None:
            found = value
    return found


async def until(
    pending: Awaitable[object], seconds: float, stop: asyncio.Event | None
) -> None:
    """Return when ``pending`` ends, ``seconds`` pass or ``stop`` is set, whichever is
    first (RES-18, RES-21); raise what ``pending`` raised.

    ``pending`` is waited on in a task of its own. A coroutine is run in that task and,
    however the wait ends, cancelled included, cancelled if it is still running and its
    end awaited, so the library's ``finally`` has run before this returns or raises: an
    abandoned read leaves no waiter behind. A Future or Task the library returns is the
    library's: it is only no longer waited on, never cancelled, so another reader may
    still wait on it and the library may still resolve it.
    """
    waited = asyncio.ensure_future(unshared(pending))
    racing: set[asyncio.Future[object]] = {waited}
    stopping = None
    if stop is not None:
        stopping = asyncio.ensure_future(stop.wait())
        racing.add(stopping)
    try:
        await asyncio.wait(racing, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
    finally:
        if stopping is not None:
            stopping.cancel()
        if not waited.done():
            waited.cancel()
            await _ended(waited)
    if not waited.cancelled() and (error := waited.exception()) is not None:
        raise error


async def _ended(waited: asyncio.Future[object]) -> None:
    """Return once ``waited`` is done, its ``finally`` run, however often this is
    cancelled meanwhile; then raise the cancel, if one came.

    The SDK cancels a request through an anyio scope, which cancels again at every
    await until the scope is left: the shield keeps it out, and the loop catches a
    plain task's cancel.
    """
    cancelled: asyncio.CancelledError | None = None
    while not waited.done():
        try:
            with anyio.CancelScope(shield=True):
                await asyncio.wait((waited,))
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        raise cancelled


async def unshared(pending: Awaitable[object]) -> object:
    """``pending``'s value; a Future or Task is shielded, so cancelling the wait never
    cancels it."""
    if asyncio.isfuture(pending):
        return await asyncio.shield(pending)
    return await pending
