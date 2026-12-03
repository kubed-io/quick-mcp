"""QuickMCP.route, QuickMCP.schema and tool(): the registry a server's routes go in."""

from __future__ import annotations

import pytest
from fastmcp.utilities.tests import asgi_server
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.websockets import WebSocket

from kubed.mcp import QuickMCP
from kubed.mcp.openapi import _ToolSchema, _unlisted, tool

pytestmark = pytest.mark.unit


class Flow(BaseModel):
    steps: list[str] = []


class Saved(BaseModel):
    name: str


async def handler(request: Request) -> JSONResponse:
    return JSONResponse({})


async def other(request: Request) -> JSONResponse:
    return JSONResponse({})


async def echo(websocket: WebSocket) -> None:
    await websocket.accept()
    await websocket.close()


async def test_a_declared_route_is_served_and_recorded():
    mcp = QuickMCP("t", environ={})

    @mcp.route(
        "PUT", "/flows/{name}", body=Flow, response=Saved, errors={404: "No such flow."}
    )
    async def save_flow(request: Request) -> JSONResponse:
        """Save a flow.

        Replaces one of the same name."""
        return JSONResponse({"name": request.path_params["name"]})

    assert save_flow.__name__ == "save_flow"
    (route,) = mcp._routes.routes
    assert (route.methods, route.path, route.body, route.response) == (
        ("PUT",),
        "/flows/{name}",
        Flow,
        Saved,
    )
    assert route.errors == {404: "No such flow."}
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        assert (await http.put("/flows/a", json={})).json() == {"name": "a"}


def test_two_servers_never_share_routes():
    one = QuickMCP("a", environ={})
    two = QuickMCP("b", environ={})
    one.route("GET", "/x")(handler)
    assert len(one._routes.routes) == 1
    assert two._routes.routes == []


def test_a_method_list_is_upper_cased():
    mcp = QuickMCP("t", environ={})
    mcp.route(["get", "post"], "/x")(handler)
    assert mcp._routes.routes[0].methods == ("GET", "POST")


def test_an_unknown_method_is_refused():
    mcp = QuickMCP("t", environ={})
    with pytest.raises(
        ValueError,
        match="route method 'FETCH' is not one of GET, POST, PUT, PATCH, DELETE, OPTIONS",
    ):
        mcp.route("FETCH", "/x")(handler)
    assert mcp._routes.routes == []


def test_a_route_declared_twice_is_refused():
    mcp = QuickMCP("t", environ={})
    mcp.route("GET", "/x")(handler)
    with pytest.raises(ValueError, match="route GET /x is declared twice"):
        mcp.route(["GET", "POST"], "/x")(other)


def test_schema_registers_a_model_and_returns_it():
    mcp = QuickMCP("t", environ={})
    before = mcp._routes.version

    @mcp.schema
    class M(BaseModel):
        a: int

    assert issubclass(M, BaseModel)
    assert mcp._routes.models == [M]
    assert mcp._routes.version > before


def test_tool_names_a_tool():
    assert tool("navigate") == _ToolSchema("navigate")


def test_a_plain_custom_route_is_unlisted():
    mcp = QuickMCP("t", environ={})
    mcp.custom_route("/plain", methods=["GET"])(handler)
    mcp.custom_route("/quiet", methods=["GET"], include_in_schema=False)(handler)
    mcp.route("GET", "/declared")(other)
    mcp.websocket_route("/live", echo)
    assert _unlisted(mcp) == [("GET", "/plain")]


def test_a_distribution_is_read_only_and_defaults_to_none():
    assert QuickMCP("t", environ={}).distribution is None
    mcp = QuickMCP("t", environ={}, distribution="kubed-mcp")
    assert mcp.distribution == "kubed-mcp"
    with pytest.raises(AttributeError):
        mcp.distribution = "x"  # type: ignore[misc]
