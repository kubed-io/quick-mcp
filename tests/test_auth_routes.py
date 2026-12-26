"""The route check: a declared route refuses a caller whose bearer doesn't get in."""

from __future__ import annotations

import functools

import httpx2 as httpx
import pytest
from fastmcp.server.auth import MultiAuth, StaticTokenVerifier
from fastmcp.utilities.tests import asgi_server
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount

from kubed.mcp import QuickMCP
from kubed.mcp.auth import TokenAuth, principal

BEARER = {"Authorization": "Bearer s3cret"}


async def _who(request: Request) -> JSONResponse:
    who = principal()
    return JSONResponse({"who": None if who is None else who.subject})


def _server(
    environ: dict[str, str] | None = None, *, sync: bool = False, **route
) -> tuple[QuickMCP, list[str]]:
    """A server with ``TokenAuth``, ``AUTH_TOKEN=s3cret`` unless ``environ`` is given,
    and ``GET /thing``, a plain handler when ``sync``; and the requests it served."""
    environ = {"AUTH_TOKEN": "s3cret"} if environ is None else environ
    mcp = QuickMCP("t", components=[TokenAuth()], environ=environ)
    ran: list[str] = []

    def get_thing(request: Request) -> JSONResponse:
        """A thing."""
        ran.append(request.url.path)
        who = principal()
        return JSONResponse({"who": None if who is None else who.subject})

    @functools.wraps(get_thing)
    async def get_thing_async(request: Request) -> JSONResponse:
        return get_thing(request)

    mcp.route("GET", "/thing", **route)(get_thing if sync else get_thing_async)
    return mcp, ran


async def _get(mcp: QuickMCP, *paths: str, headers=None) -> list[httpx.Response]:
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        return [await http.get(path, headers=headers) for path in paths]


@pytest.mark.parametrize(
    ("headers", "sync"),
    [
        (None, False),
        ({"Authorization": "Bearer nope"}, False),
        ({"Authorization": "Basic s3cret"}, False),
        ({"Authorization": "Bearer s3cret☃".encode()}, False),
        (None, True),
    ],
    ids=["none", "wrong", "basic", "non-ascii", "none-sync"],
)
async def test_a_declared_route_refuses_a_missing_or_wrong_bearer(
    headers, sync: bool
) -> None:  # AUTH-13
    mcp, ran = _server(sync=sync)
    [got] = await _get(mcp, "/thing", headers=headers)
    assert got.status_code == 401
    assert got.headers["WWW-Authenticate"] == "Bearer"
    assert got.json() == {"error": "unauthorized", "detail": None}
    assert ran == []


@pytest.mark.parametrize(("scheme", "sync"), [("bearer", False), ("Bearer", True)])
async def test_a_declared_route_lets_the_token_in(
    scheme: str, sync: bool
) -> None:  # AUTH-13
    [got] = await _get(
        _server(sync=sync)[0], "/thing", headers={"Authorization": f"{scheme} s3cret"}
    )
    assert got.status_code == 200
    assert got.json() == {"who": "admin"}


async def test_a_route_left_out_of_the_document_is_checked() -> None:  # AUTH-13, OAS-2
    [got] = await _get(_server(include_in_schema=False)[0], "/thing")
    assert got.status_code == 401


async def test_open_routes_stay_open() -> None:  # AUTH-13, HLT-6, OAS-11, APP-4
    paths = (
        "/open",
        "/custom",
        "/health",
        "/ready",
        "/openapi.json",
        "/openapi.yaml",
        "/config.schema.json",
    )
    mcp, _ = _server()
    mcp.route("GET", "/open", public=True)(_who)
    mcp.custom_route("/custom", methods=["GET"])(_who)
    assert [got.status_code for got in await _get(mcp, *paths)] == [200] * 7


async def test_a_mounted_app_is_checked_and_knows_its_caller() -> None:  # AUTH-13
    inner = _server()[0].server.http_app()
    app = Starlette(routes=[Mount("/api", app=inner)])
    transport = httpx.ASGITransport(app=app)
    async with (
        inner.router.lifespan_context(inner),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http,
    ):
        refused = await http.get("/api/thing")
        let_in = await http.get("/api/thing", headers=BEARER)
    assert refused.status_code == 401
    assert let_in.json() == {"who": "admin"}


async def test_the_document_is_the_same_with_the_check() -> None:  # AUTH-13, OAS-9
    signed, plain = [
        (await _get(_server(environ)[0], "/openapi.json"))[0].json()["paths"]["/thing"]
        for environ in (None, {})
    ]
    assert signed["get"].pop("security") == [{"bearer": []}]
    assert signed == plain
    assert plain["get"]["operationId"] == "get_thing"


async def test_a_route_refuses_what_mcp_refuses_for_its_scopes() -> None:  # AUTH-13
    tokens = {"a": {"client_id": "c", "scopes": []}, "b": {"client_id": "c"}}
    tokens["b"]["scopes"] = ["read"]
    # The scope is the provider's own, beside a verifier that checks none.
    given = MultiAuth(verifiers=[StaticTokenVerifier(tokens)], required_scopes=["read"])
    mcp = QuickMCP("t", auth=given, components=[TokenAuth()], environ={})
    mcp.route("GET", "/thing")(_who)
    [lacking] = await _get(mcp, "/thing", headers={"Authorization": "Bearer a"})
    [holding] = await _get(mcp, "/thing", headers={"Authorization": "Bearer b"})
    assert lacking.status_code == 401
    # Another provider's caller has no principal (decision 16 of the epic's plan).
    assert (holding.status_code, holding.json()) == (200, {"who": None})
