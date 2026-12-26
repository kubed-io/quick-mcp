"""The handshake check: a WebSocket served with `mcp.websocket_route` is checked as a
declared route is, unless it is public, and its endpoint finds its caller."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocket

from kubed.mcp import QuickMCP
from kubed.mcp.auth import OidcAuth, TokenAuth, principal


def _server(
    environ: dict[str, str] | None = None,
    *,
    public: bool = False,
    endpoint: Callable[..., Any] | None = None,
    kind: type = TokenAuth,
) -> tuple[QuickMCP, list[str]]:
    """A server with ``kind``, ``AUTH_TOKEN=s3cret`` unless ``environ`` is given, and
    ``endpoint`` (by default ``_who``) at ``/live/{name}``; and the names ``_who`` ran
    for."""
    environ = {"AUTH_TOKEN": "s3cret"} if environ is None else environ
    mcp = QuickMCP("t", components=[kind()], environ=environ)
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
