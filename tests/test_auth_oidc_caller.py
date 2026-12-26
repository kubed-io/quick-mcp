"""The caller a JWT makes: in a tool, a route, a public route and a task's worker."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import anyio
import pytest
from fastmcp import Client
from fastmcp.server.auth.providers import jwt as fastmcp_jwt
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from fastmcp.utilities.tests import asgi_server
from fastmcp_tasks.client import call_tool_task
from gateway_server import over_http
from jwks import Issuer, issuer_fixture  # noqa: F401
from starlette.requests import Request
from starlette.responses import JSONResponse

from kubed.mcp import Inject, QuickMCP
from kubed.mcp.auth import OidcAuth, Principal, principal
from kubed.mcp.tasks import TasksComponent

ALICE = {"kind": "oidc", "subject": "6b0f", "username": "alice", "roles": ["mcp"]}
ALICE["admin"] = False


def _shown(who: Principal | None) -> dict | None:
    if who is None:
        return None
    shown = {"kind": who.kind, "subject": who.subject, "username": who.username}
    return shown | {"roles": list(who.roles), "admin": who.admin}


def _server(issuer: Issuer, *components) -> QuickMCP:
    environ = {
        "OIDC_ISSUER": issuer.issuer,
        "OIDC_AUDIENCE": issuer.audience,
        "OIDC_JWKS_URI": issuer.jwks_uri,
        "OIDC_ROLES": "mcp",
    }
    mcp = QuickMCP("t", components=[*components, OidcAuth()], environ=environ)

    @mcp.tool
    def whoami(who: Inject[Principal]) -> dict | None:
        return _shown(who)

    @mcp.route("GET", "/thing")
    async def get_thing(request: Request) -> JSONResponse:
        """A thing."""
        return JSONResponse(_shown(principal()))

    @mcp.route("GET", "/open", public=True)
    async def get_open(request: Request) -> JSONResponse:
        """An open thing."""
        return JSONResponse(_shown(principal()))

    return mcp


async def test_off_http_every_call_is_anonymous(issuer: Issuer) -> None:  # AUTH-5
    async with Client(_server(issuer).server) as client:
        got = (await client.call_tool("whoami", {})).data
    assert got == {
        "kind": "anonymous",
        "subject": "anonymous",
        "username": None,
        "roles": [],
        "admin": True,
    }


async def test_a_tool_and_a_route_get_the_jwts_principal(issuer: Issuer) -> None:
    # AUTH-10, AUTH-11
    mcp = _server(issuer)
    bearer = {"Authorization": f"Bearer {issuer.mint()}"}
    async with over_http(mcp, headers=bearer) as client:
        assert (await client.call_tool("whoami", {})).data == ALICE
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        assert (await http.get("/thing", headers=bearer)).json() == ALICE
        assert (await http.get("/open", headers=bearer)).json() == ALICE
        foreign = issuer.mint(keys=RSAKeyPair.generate())
        for headers in ({}, {"Authorization": f"Bearer {foreign}"}):
            assert (await http.get("/open", headers=headers)).json() is None


@pytest.mark.parametrize(
    ("mint", "expected"),
    [
        ({}, ALICE),
        (
            {"subject": "", "claims": {"preferred_username": "zoë"}},
            ALICE | {"subject": "preferred_username:zoë", "username": "zoë"},
        ),
    ],
)
async def test_a_task_worker_gets_it_after_the_jwt_expired(
    issuer: Issuer, monkeypatch, mint, expected
) -> None:  # AUTH-12
    gate, seen = asyncio.Event(), []
    mcp = _server(issuer, TasksComponent())

    @mcp.tool(task=True)
    async def later() -> bool:
        await gate.wait()
        seen.append(_shown(principal()))  # Inject[Principal]'s path, read after exp
        return True

    jwt = issuer.mint(**mint)
    expired = SimpleNamespace(time=lambda: time.time() + 3600)
    with anyio.fail_after(20):
        async with over_http(mcp, headers={"Authorization": f"Bearer {jwt}"}) as c:
            task = await call_tool_task(c, "later")
            # FastMCP's JWT clock only: past exp while the worker runs.
            monkeypatch.setattr(fastmcp_jwt, "time", expired)
            assert await mcp.auth.verify_token(jwt) is None
            gate.set()
            while not seen:
                await asyncio.sleep(0.01)
            monkeypatch.setattr(fastmcp_jwt, "time", time)  # the client polls again
            assert (await task.result()).data is True
    assert seen == [expected]
