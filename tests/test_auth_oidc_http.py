"""Who gets in over HTTP with `OidcAuth`, alone or beside `TokenAuth`, end to end."""

from __future__ import annotations

import logging

import pytest
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from fastmcp.utilities.tests import asgi_server
from jwks import Issuer, issuer_fixture  # noqa: F401
from starlette.requests import Request
from starlette.responses import JSONResponse

from kubed.mcp import QuickMCP
from kubed.mcp.auth import OidcAuth, TokenAuth, principal

ACCEPT = {"Accept": "application/json, text/event-stream"}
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
OPEN = (
    "/open",
    "/health",
    "/ready",
    "/openapi.json",
    "/openapi.yaml",
    "/config.schema.json",
)


def _server(issuer: Issuer, kinds: list, token: str = "s3cret") -> QuickMCP:
    environ = {
        "OIDC_ISSUER": issuer.issuer,
        "OIDC_AUDIENCE": issuer.audience,
        "OIDC_JWKS_URI": issuer.jwks_uri,
        "OIDC_ROLES": "mcp",
    }
    if TokenAuth in kinds:
        environ["AUTH_TOKEN"] = token
    mcp = QuickMCP("t", components=[k() for k in kinds], environ=environ)

    @mcp.route("GET", "/thing")
    async def get_thing(request: Request) -> JSONResponse:
        """A thing."""
        return JSONResponse({"who": principal().subject})

    @mcp.route("GET", "/open", public=True)
    async def get_open(request: Request) -> JSONResponse:
        """An open thing."""
        return JSONResponse({})

    return mcp


@pytest.mark.parametrize(
    "kinds", [[OidcAuth], [OidcAuth, TokenAuth]], ids=["oidc", "both"]
)
async def test_who_gets_in_over_http(
    issuer: Issuer, kinds: list, caplog, monkeypatch
) -> None:  # AUTH-5, AUTH-13, AUTH-14
    # FastMCP's own lines too: its logger is at INFO, and doesn't propagate.
    monkeypatch.setattr(logging.getLogger("fastmcp"), "propagate", True)
    bearers = {
        "jwt": issuer.mint(),
        "token": "s3cret",
        "no-role": issuer.mint(claims={"roles": ["viewer"]}),
        "foreign": issuer.mint(keys=RSAKeyPair.generate()),
        "none": None,
    }
    let_in = {"jwt", "token"} if TokenAuth in kinds else {"jwt"}
    with caplog.at_level(logging.DEBUG), caplog.at_level(logging.DEBUG, "fastmcp"):
        async with (
            asgi_server(_server(issuer, kinds).server) as running,
            running.http_client() as http,
        ):
            for name, bearer in bearers.items():
                headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
                route = await http.get("/thing", headers=headers)
                call = await http.post(
                    "/mcp", headers={**headers, **ACCEPT}, json=INITIALIZE
                )
                expected = 200 if name in let_in else 401
                assert (route.status_code, call.status_code) == (expected,) * 2, name
                if expected == 401:
                    assert route.headers["WWW-Authenticate"] == "Bearer"
                    assert route.json() == {"error": "unauthorized", "detail": None}
            opened = [await http.get(path) for path in OPEN]
    assert [got.status_code for got in opened] == [200] * len(OPEN)
    for probe in (opened[1].json(), opened[2].json()):  # AUTH-14: no report
        assert "oidc" not in {**probe, **probe["components"]}
    secrets = [bearer for bearer in bearers.values() if bearer]
    for record in caplog.records:  # review focus 5
        text = record.getMessage() + repr(record.args)
        assert not [secret for secret in secrets if secret in text], record.name


async def test_an_unreachable_issuer_is_a_401(issuer: Issuer) -> None:  # AUTH-9
    issuer.down = True
    headers = {"Authorization": f"Bearer {issuer.mint()}"}
    async with (
        asgi_server(_server(issuer, [OidcAuth]).server) as running,
        running.http_client() as http,
    ):
        route = await http.get("/thing", headers=headers)
        call = await http.post("/mcp", headers={**headers, **ACCEPT}, json=INITIALIZE)
    assert (route.status_code, call.status_code) == (401, 401)


async def test_a_failed_token_read_still_lets_a_jwt_in(
    issuer: Issuer, tmp_path
) -> None:  # AUTH-5, CFG-28
    token = tmp_path / "t"
    token.write_text("s3cret\n")
    mcp = _server(issuer, [TokenAuth, OidcAuth], token=f"file://{token}")
    token.unlink()
    headers = {"Authorization": f"Bearer {issuer.mint()}"}
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        route = await http.get("/thing", headers=headers)
        call = await http.post("/mcp", headers={**headers, **ACCEPT}, json=INITIALIZE)
    assert (route.status_code, call.status_code) == (200, 200)
