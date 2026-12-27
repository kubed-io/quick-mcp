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
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}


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


async def test_a_rotated_token_file_is_followed(tmp_path) -> None:  # AUTH-5, CFG-27
    token = tmp_path / "t"
    token.write_text("one\n")
    mcp = _server({"AUTH_TOKEN": f"file://{token}"})
    async with asgi_server(mcp.server) as running, running.http_client() as http:

        async def codes(*bearers: str) -> list[int]:
            got = []
            for bearer in bearers:
                headers = {"Authorization": f"Bearer {bearer}"}
                got.append((await http.get("/thing", headers=headers)).status_code)
                call = await http.post(
                    "/mcp",
                    headers={
                        **headers,
                        "Accept": "application/json, text/event-stream",
                    },
                    json=INITIALIZE,
                )
                got.append(call.status_code)
            return got

        assert await codes("one") == [200, 200]
        token.write_text("two\n")
        assert await codes("two", "one") == [200, 200, 401, 401]
        token.write_text(" \n")
        assert await codes("two", "one") == [401] * 4
        token.write_text("two\n")
        if os.geteuid() != 0:  # root reads a file of mode 000
            token.chmod(0)
            assert await codes("two") == [401] * 2
            token.chmod(0o600)
        token.unlink()
        assert await codes("two", "one") == [401] * 4
