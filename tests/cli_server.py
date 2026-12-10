"""A server entrypoint of its own for the CLI tests: ``cli_server.py [command] [flags]``.

Its one component, ``Gate``, refuses to start with exit code 3 when ``GATE=closed``, and
prints ``gate: stopped`` to stderr when it stops. Its ``job`` command takes arguments of its
own, ``start --name NAME [--label K=V]...`` and ``stop``, and prints them with the port as JSON.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

from kubed.mcp import Cli, Command, Component, LoadedConfig, QuickMCP, Refused
from kubed.mcp.cli import Invocation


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


def _job_arguments(parser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start", help="start a job")
    start.add_argument("--name", required=True)
    start.add_argument("--label", action="append", default=[])
    actions.add_parser("stop", help="stop the job")


def _job(inv: Invocation) -> None:
    assert inv.loaded is not None and inv.args is not None
    port = inv.loaded.config.server.port
    print(json.dumps({**vars(inv.args), "port": port}))


cli = Cli(
    "cli-server",
    build=_build,
    components=[Gate()],
    commands={
        "job": Command(_job, "load", "start and stop a job", arguments=_job_arguments)
    },
)

if __name__ == "__main__":
    raise SystemExit(cli())
