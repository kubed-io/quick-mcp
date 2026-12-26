"""Who gets in to a server with `TokenAuth`, end to end."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import PythonStdioTransport
from fastmcp.utilities.tests import asgi_server
from gateway_server import over_http
from starlette.responses import JSONResponse

from kubed.mcp import Inject, QuickMCP
from kubed.mcp.auth import Principal, TokenAuth, principal

NONE: dict[str, str] = {}
TOKEN = {"Authorization": "Bearer s3cret"}
WRONG = {"Authorization": "Bearer nope"}


def _server(environ: dict[str, str]) -> QuickMCP:
    mcp = QuickMCP("t", components=[TokenAuth()], environ=environ)

    @mcp.tool
    def whoami(who: Inject[Principal]) -> str:
        """The subject of the caller."""
        return who.subject

    @mcp.route("GET", "/thing")
    async def get_thing(request) -> JSONResponse:
        """A thing."""
        return JSONResponse({"who": principal().subject})

    @mcp.route("GET", "/open", public=True)
    async def get_open(request) -> JSONResponse:
        """An open thing."""
        who = principal()
        return JSONResponse({"who": None if who is None else who.subject})

    return mcp


@pytest.mark.parametrize(
    ("environ", "headers", "mcp_who", "route_who", "public_who"),
    [
        ({}, NONE, "anonymous", "anonymous", "anonymous"),
        ({}, TOKEN, "anonymous", "anonymous", "anonymous"),
        ({}, WRONG, "anonymous", "anonymous", "anonymous"),
        ({"AUTH_TOKEN": "s3cret"}, NONE, None, None, None),
        ({"AUTH_TOKEN": "s3cret"}, TOKEN, "admin", "admin", "admin"),
        ({"AUTH_TOKEN": "s3cret"}, WRONG, None, None, None),
    ],
    ids=[
        "nothing-none",
        "nothing-token",
        "nothing-wrong",
        "set-none",
        "set-token",
        "set-wrong",
    ],
)
async def test_who_gets_in(
    environ, headers, mcp_who, route_who, public_who
) -> None:  # AUTH-5
    mcp = _server(environ)
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        route = await http.get("/thing", headers=headers)
        public = await http.get("/open", headers=headers)
        mcp_call = await http.post(
            "/mcp",
            headers={**headers, "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
    assert public.status_code == 200
    assert public.json() == {"who": public_who}
    if route_who is None:
        assert route.status_code == 401
        assert mcp_call.status_code == 401
        return
    assert route.json() == {"who": route_who}
    async with over_http(mcp, headers=headers) as client:
        assert (await client.call_tool("whoami", {})).data == mcp_who


async def test_on_stdio_nothing_is_checked() -> None:  # AUTH-5
    script = Path(__file__).parent / "auth_server.py"
    transport = PythonStdioTransport(
        script, env={**os.environ, "AUTH_TOKEN": "s3cret"}, python_cmd=sys.executable
    )
    async with Client(transport) as client:
        assert (await client.call_tool("whoami", {})).data == "anonymous"


async def test_a_server_with_neither_component_is_unchanged() -> None:  # AUTH-2
    mcp = QuickMCP("t", environ={})

    @mcp.route("GET", "/thing")
    async def get_thing(request) -> JSONResponse:
        """A thing."""
        return JSONResponse({"ok": True})

    assert mcp.auth is None
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        assert (await http.get("/thing")).json() == {"ok": True}
