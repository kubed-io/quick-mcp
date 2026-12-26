"""QuickMCP.route, QuickMCP.schema and tool(): the registry a server's routes go in."""

from __future__ import annotations

import functools

import pytest
from fastmcp.utilities.tests import asgi_server
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.websockets import WebSocket

from kubed.mcp import QuickMCP
from kubed.mcp.openapi import Param, _ToolSchema, _unlisted, tool

pytestmark = pytest.mark.unit

# These tests count the routes a server declared, so the built-in routes are off.
OFF = {"OPENAPI": "false"}
_PROBES = {"/started", "/health", "/ready"}


def _declared(mcp):
    """The routes the test declared: the health probes are always on."""
    return [r for r in mcp._routes.routes if r.path not in _PROBES]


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
    mcp = QuickMCP("t", environ=OFF)

    @mcp.route(
        "PUT", "/flows/{name}", body=Flow, response=Saved, errors={404: "No such flow."}
    )
    async def save_flow(request: Request) -> JSONResponse:
        """Save a flow.

        Replaces one of the same name."""
        return JSONResponse({"name": request.path_params["name"]})

    assert save_flow.__name__ == "save_flow"
    (route,) = _declared(mcp)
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
    one = QuickMCP("a", environ=OFF)
    two = QuickMCP("b", environ=OFF)
    one.route("GET", "/x")(handler)
    assert len(_declared(one)) == 1
    assert _declared(two) == []


def test_a_method_list_is_upper_cased():
    mcp = QuickMCP("t", environ=OFF)
    mcp.route(["get", "post"], "/x")(handler)
    assert _declared(mcp)[0].methods == ("GET", "POST")


def test_an_unknown_method_is_refused():
    mcp = QuickMCP("t", environ=OFF)
    with pytest.raises(
        ValueError,
        match="route method 'FETCH' is not one of GET, POST, PUT, PATCH, DELETE, OPTIONS",
    ):
        mcp.route("FETCH", "/x")(handler)
    assert _declared(mcp) == []


def test_a_route_declared_twice_is_refused():
    mcp = QuickMCP("t", environ=OFF)
    mcp.route("GET", "/x")(handler)
    with pytest.raises(ValueError, match="route GET /x is declared twice"):
        mcp.route(["GET", "POST"], "/x")(other)


def test_schema_registers_a_model_and_returns_it():
    mcp = QuickMCP("t", environ=OFF)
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
    mcp = QuickMCP("t", environ=OFF)
    mcp.custom_route("/plain", methods=["GET"])(handler)
    mcp.custom_route("/quiet", methods=["GET"], include_in_schema=False)(handler)
    mcp.route("GET", "/declared")(other)

    async def inner(request: Request) -> JSONResponse:
        return JSONResponse({})

    # A public route is served as declared, even a handler that wraps another.
    @mcp.route("GET", "/public", public=True)
    @functools.wraps(inner)
    async def public(request: Request) -> JSONResponse:
        return await inner(request)

    mcp.websocket_route("/live", echo)
    assert _unlisted(mcp) == [("GET", "/plain")]


def test_a_distribution_is_read_only_and_defaults_to_none():
    assert QuickMCP("t", environ=OFF).distribution is None
    mcp = QuickMCP("t", environ={}, distribution="kubed-mcp")
    assert mcp.distribution == "kubed-mcp"
    with pytest.raises(AttributeError):
        mcp.distribution = "x"  # type: ignore[misc]


def test_parameters_and_a_media_type_are_recorded():
    mcp = QuickMCP("t", environ=OFF)
    params = [Param("page", schema=int), Param("X-Id", "header", required=True)]
    mcp.route("POST", "/up", parameters=params, media_type="multipart/form-data")(
        handler
    )
    (route,) = _declared(mcp)
    assert route.parameters == tuple(params)
    assert route.media_type == "multipart/form-data"
    assert route.parameters[0].in_ == "query"


@pytest.mark.parametrize(
    ("params", "path", "message"),
    [
        ([Param("a", "cookie")], "/x", "not query or header"),
        ([Param("a"), Param("a")], "/x", "declared twice"),
        ([Param("id")], "/x/{id}", "also a path parameter"),
        ([Param("id")], "/x/{id:int}", "also a path parameter"),
    ],
)
def test_a_bad_parameter_is_refused(params, path, message):
    mcp = QuickMCP("t", environ=OFF)
    with pytest.raises(ValueError, match=message):
        mcp.route("GET", path, parameters=params)(handler)
    assert _declared(mcp) == []


def test_the_same_name_in_query_and_header_is_allowed():
    mcp = QuickMCP("t", environ=OFF)
    mcp.route("GET", "/x", parameters=[Param("a"), Param("a", "header")])(handler)
    assert len(_declared(mcp)) == 1


def test_a_method_repeated_in_one_call_is_refused():
    mcp = QuickMCP("t", environ=OFF)
    with pytest.raises(ValueError, match="route GET /x is declared twice"):
        mcp.route(["GET", "get"], "/x")(handler)
    assert _declared(mcp) == []


def test_an_empty_method_list_is_refused():
    mcp = QuickMCP("t", environ=OFF)
    with pytest.raises(ValueError, match="at least one method"):
        mcp.route([], "/x")(handler)
    assert _declared(mcp) == []


async def test_a_route_left_out_of_the_schema_is_still_served():
    mcp = QuickMCP("t", environ=OFF)
    mcp.route("GET", "/admin", include_in_schema=False)(handler)
    assert _declared(mcp)[0].include_in_schema is False
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        assert (await http.get("/admin")).status_code == 200
