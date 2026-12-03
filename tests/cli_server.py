"""A server entrypoint of its own for the CLI tests: ``cli_server.py [command] [flags]``.

Its one component, ``Gate``, refuses to start with exit code 3 when ``GATE=closed``, and
prints ``gate: stopped`` to stderr when it stops.
"""

from __future__ import annotations

import asyncio
import os
import sys

from kubed.mcp import Cli, Component, LoadedConfig, QuickMCP, Refused


class Gate(Component):
    async def start(self, section) -> None:
        if os.environ.get("GATE") == "closed":
            raise Refused("gate closed", code=int(os.environ.get("GATE_CODE", "3")))

    async def stop(self) -> None:
        if os.environ.get("SLOW_STOP"):
            print("stop-begin", flush=True)
            await asyncio.sleep(3)
            print("stop-end", flush=True)
        print("gate: stopped", file=sys.stderr, flush=True)


def _build(loaded: LoadedConfig) -> QuickMCP:
    return QuickMCP("cli-server", loaded=loaded)


cli = Cli("cli-server", build=_build, components=[Gate()])

if __name__ == "__main__":
    raise SystemExit(cli())
