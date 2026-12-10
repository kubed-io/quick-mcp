"""A server of its own for the shutdown tests: ``shutdown_server.py [ping] [wait] [poll]``.

It serves over HTTP as its env vars say (``TRANSPORT``, ``HOST``, ``PORT`` and the
rest), with one tool, ``slow``, that prints ``slow: started`` and sleeps the seconds it
is given. With ``ping``, the
SDK commits a listen's event stream and pings it every 0.2 s instead of every 15 s.
With ``wait``, it serves the library ``Held``: ``held://it`` reads ``held``, and a
``?wait=`` on it prints ``held: waiting`` and waits on a change that never comes. With
``poll``, ``GET /poll`` is a long poll of the server's own: it prints ``poll: waiting``
and answers ``stopped`` at the server's stop (``mcp.stopping``), or ``timed out`` after
60 s.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys

from starlette.requests import Request
from starlette.responses import PlainTextResponse

from kubed.mcp import Component, QuickMCP
from kubed.mcp.resources import Library, item

if "ping" in sys.argv[1:]:
    import mcp.server._streamable_http_modern

    mcp.server._streamable_http_modern._SSE_PING_INTERVAL = 0.2


class Marker(Component):
    async def stop(self) -> None:
        print("marker: stopped", file=sys.stderr, flush=True)


class Held(Library):
    """One item whose wait ends only when the server stops."""

    scheme = "held"

    @item("it", waits="hold")
    def it(self, caller) -> str:
        return "held"

    def hold(self, caller):
        print("held: waiting", flush=True)
        return asyncio.Event().wait()


server = QuickMCP("shutdown", components=[Marker()])
if "wait" in sys.argv[1:]:
    server.add_library(Held())

if "poll" in sys.argv[1:]:

    @server.custom_route("/poll", methods=["GET"])
    async def poll(request: Request) -> PlainTextResponse:
        stopping = server.stopping
        print("poll: waiting", flush=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stopping.wait(), 60)
        return PlainTextResponse("stopped" if stopping.is_set() else "timed out")


@server.tool
async def slow(seconds: float) -> str:
    """Says it started, on stdout, then sleeps ``seconds`` and answers."""
    print("slow: started", flush=True)
    await asyncio.sleep(seconds)
    return f"slept {seconds}"


server.run()
