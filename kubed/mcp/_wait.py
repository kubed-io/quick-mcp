"""A read that waits: the ``?wait=`` query, its durations and the wait (RES-16 to 21).

The library layer reads the query and races the library's awaitable against the clock
and the server's stop; the library says only what a change is. This module imports no
FastMCP.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Awaitable

__all__ = ["WAIT_SOURCE", "duration", "until", "wait_value"]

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
    """Return when ``pending`` ends, ``seconds`` pass or ``stop`` is set."""
    raise NotImplementedError
