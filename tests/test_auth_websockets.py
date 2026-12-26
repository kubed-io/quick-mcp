"""The handshake check: a WebSocket served with `mcp.websocket_route` is checked as a
declared route is, unless it is public, and its endpoint finds its caller."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from fastmcp.server.auth import MultiAuth, StaticTokenVerifier
from jwks import Issuer, issuer_fixture  # noqa: F401
from starlette.endpoints import WebSocketEndpoint
from starlette.testclient import TestClient, WebSocketDenialResponse
from starlette.websockets import WebSocket

from kubed.mcp import QuickMCP
from kubed.mcp.auth import OidcAuth, TokenAuth, principal

BEARER = {"Authorization": "Bearer s3cret"}


def _server(
    environ: dict[str, str] | None = None,
    *,
    public: bool = False,
    endpoint: Callable[..., Any] | None = None,
    kind: type = TokenAuth,
    **options: Any,
) -> tuple[QuickMCP, list[str]]:
    """A server with ``kind``, ``AUTH_TOKEN=s3cret`` unless ``environ`` is given, and
    ``endpoint`` (by default ``_who``) at ``/live/{name}``; and the names ``_who`` ran
    for. ``options`` go to ``QuickMCP``."""
    environ = {"AUTH_TOKEN": "s3cret"} if environ is None else environ
    mcp = QuickMCP("t", components=[kind()], environ=environ, **options)
    ran: list[str] = []

    async def _who(websocket: WebSocket) -> None:
        name = websocket.path_params["name"]
        ran.append(name)
        await websocket.accept()
        who = principal()
        await websocket.send_json(
            {"who": None if who is None else who.subject, "name": name}
        )
        await websocket.close()

    mcp.websocket_route("/live/{name}", endpoint or _who, name="live", public=public)
    return mcp, ran


def _refused(client: TestClient, headers: dict[str, str]) -> WebSocketDenialResponse:
    """The denial a handshake to ``/live/a`` with ``headers`` gets."""
    with (
        pytest.raises(WebSocketDenialResponse) as refused,
        client.websocket_connect("/live/a", headers=headers),
    ):
        pass
    return refused.value


@pytest.mark.parametrize("kind", [TokenAuth, OidcAuth])
def test_with_nothing_set_a_websocket_gets_in_as_anonymous(kind: type) -> None:
    # AUTH-16, AUTH-11
    mcp, ran = _server({}, kind=kind)
    app = mcp.server.http_app()
    with TestClient(app) as client, client.websocket_connect("/live/a") as socket:
        assert socket.receive_json() == {"who": "anonymous", "name": "a"}
    assert ran == ["a"]
    assert app.url_path_for("live", name="a") == "/live/a"


def test_principal_in_a_websocket_names_the_sign_in_to_add() -> None:  # AUTH-11
    mcp = QuickMCP("t", environ={})

    async def ask(websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            principal()
        except LookupError as error:
            await websocket.send_text(str(error))
        await websocket.close()

    mcp.websocket_route("/live/{name}", ask)
    with (
        TestClient(mcp.server.http_app()) as client,
        client.websocket_connect("/live/a") as socket,
    ):
        said = socket.receive_text()
    assert "TokenAuth" in said
    assert "OidcAuth" in said


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic s3cret"}],
    ids=["none", "wrong", "basic"],
)
def test_a_websocket_refuses_a_missing_or_wrong_bearer(headers) -> None:  # AUTH-16
    mcp, ran = _server()
    with TestClient(mcp.server.http_app()) as client:
        refused = _refused(client, headers)
    assert refused.status_code == 401
    assert refused.headers["www-authenticate"] == "Bearer"
    assert refused.json() == {"error": "unauthorized", "detail": None}
    assert ran == []


def test_a_websocket_lets_the_token_in() -> None:  # AUTH-16
    mcp, _ = _server()
    with (
        TestClient(mcp.server.http_app()) as client,
        client.websocket_connect("/live/a", headers=BEARER) as socket,
    ):
        assert socket.receive_json() == {"who": "admin", "name": "a"}


async def test_without_the_denial_extension_a_websocket_closes_unaccepted() -> None:
    # AUTH-16: an ASGI server that can't send a denial response
    mcp, ran = _server()
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "scheme": "ws",
        "path": "/live/a",
        "raw_path": b"/live/a",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
        "subprotocols": [],
    }
    incoming = [{"type": "websocket.connect"}]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return incoming.pop(0) if incoming else {"type": "websocket.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await mcp.server.http_app()(scope, receive, send)
    assert [message["type"] for message in sent] == ["websocket.close"]
    assert ran == []


@pytest.mark.parametrize(
    ("headers", "who"),
    [(BEARER, "admin"), ({}, None), ({"Authorization": "Bearer nope"}, None)],
    ids=["token", "none", "wrong"],
)
def test_a_public_websocket_lets_anyone_in(headers, who) -> None:  # AUTH-16, AUTH-11
    mcp, ran = _server(public=True)
    with (
        TestClient(mcp.server.http_app()) as client,
        client.websocket_connect("/live/a", headers=headers) as socket,
    ):
        assert socket.receive_json() == {"who": who, "name": "a"}
    assert ran == ["a"]


def test_a_class_endpoint_is_checked_and_finds_its_caller() -> None:  # AUTH-16
    connected: list[str] = []

    class Who(WebSocketEndpoint):
        async def on_connect(self, websocket: WebSocket) -> None:
            await websocket.accept()
            who = principal()
            connected.append(who.subject)
            await websocket.send_text(who.subject)

    mcp, _ = _server(endpoint=Who)
    with TestClient(mcp.server.http_app()) as client:
        assert _refused(client, {}).status_code == 401
        assert connected == []
        with client.websocket_connect("/live/a", headers=BEARER) as socket:
            assert socket.receive_text() == "admin"


def test_a_websocket_takes_a_jwt_as_a_route_does(issuer: Issuer) -> None:
    # AUTH-16, AUTH-7
    environ = {
        "OIDC_ISSUER": issuer.issuer,
        "OIDC_AUDIENCE": issuer.audience,
        "OIDC_JWKS_URI": issuer.jwks_uri,
        "OIDC_ROLES": "mcp",
    }
    mcp, _ = _server(environ, kind=OidcAuth)
    signed = {"Authorization": f"Bearer {issuer.mint()}"}
    viewer = {"Authorization": f"Bearer {issuer.mint(claims={'roles': ['viewer']})}"}
    with TestClient(mcp.server.http_app()) as client:
        with client.websocket_connect("/live/a", headers=signed) as socket:
            assert socket.receive_json() == {"who": "6b0f", "name": "a"}
        assert _refused(client, viewer).status_code == 401


def test_a_websocket_refuses_what_mcp_refuses_for_its_scopes() -> None:  # AUTH-16
    tokens = {
        "a": {"client_id": "c", "scopes": []},
        "b": {"client_id": "c", "scopes": ["read"]},
    }
    # The scope is the provider's own, beside a verifier that checks none.
    given = MultiAuth(verifiers=[StaticTokenVerifier(tokens)], required_scopes=["read"])
    mcp, _ = _server({}, auth=given)
    with TestClient(mcp.server.http_app()) as client:
        assert _refused(client, {"Authorization": "Bearer a"}).status_code == 401
        with client.websocket_connect(
            "/live/a", headers={"Authorization": "Bearer b"}
        ) as socket:
            # Another provider's caller has no principal (decision 16 of the epic's plan).
            assert socket.receive_json() == {"who": None, "name": "a"}
