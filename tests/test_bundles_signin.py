"""Who a bundle route knows: checked as any route, and nobody once opened while a
sign-in is set (BND-2, BND-17)."""

from __future__ import annotations

import json

import fastmcp.server.dependencies
import fastmcp.server.http
from bundle_server import fetch, members
from fastmcp.utilities.tests import asgi_server
from plugin_server import skill, write
from starlette.requests import Request
from starlette.responses import JSONResponse

import kubed.mcp._signin
import kubed.mcp.request
from kubed.mcp import QuickMCP
from kubed.mcp.auth import TokenAuth, get_access_token, principal
from kubed.mcp.plugins import View
from kubed.mcp.request import get_http_request

BEARER = {"Authorization": "Bearer s3cret"}


def server(tmp_path, *, signed_in: bool = True, **kw) -> tuple[QuickMCP, dict]:
    """``open`` and ``secret`` under ``kit``, a view that admits ``secret`` only to a
    principal, and a rewriter on ``open``'s skill; and what each of them saw."""
    seen: dict[str, list] = {"view": [], "rewriter": []}
    mcp = (
        QuickMCP("t", components=[TokenAuth()], environ={"AUTH_TOKEN": "s3cret"})
        if signed_in
        else QuickMCP("t", config={})
    )
    for name, skill_name in (("open", "o"), ("secret", "s")):
        root = write(
            tmp_path / name,
            {
                ".claude-plugin/plugin.json": json.dumps({"name": name}),
                f"skills/{skill_name}/SKILL.md": skill(skill_name),
            },
        )
        mcp.add_plugin(root, namespace="kit")

    def view() -> View:
        request = get_http_request()
        who = principal() if signed_in else None
        key = who is not None
        seen["view"].append(
            {
                "key": key,
                "authorization": request.headers.get("authorization"),
                "principal": who,
                "token": get_access_token() if signed_in else None,
                "scope": request.headers.get("x-scope"),
            }
        )
        return View(key, lambda plugin: key or plugin.name != "secret")

    def rewriter(site, text: str) -> str:
        if site.path != "skills/o/SKILL.md":
            return text
        pair = (principal(), get_http_request().headers.get("authorization"))
        seen["rewriter"].append(pair)
        return text + f"\nseen: {pair[0]!r} {pair[1]!r}\n"

    mcp.plugin_view(view)
    if signed_in:
        mcp.add_rewriter(rewriter)
    mcp.serve_bundles(**kw)
    return mcp, seen


async def test_a_route_is_checked_unless_opened(tmp_path):
    mcp, _ = server(tmp_path)

    refused = await fetch(mcp, "/plugins/kit/open.zip")
    assert refused.status_code == 401
    assert refused.json() == {"error": "unauthorized", "detail": None}
    assert (await fetch(mcp, "/plugins/kit/secret.zip", BEARER)).status_code == 200


async def test_head_is_checked_as_get_is(tmp_path):
    mcp, _ = server(tmp_path)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        known = await http.head("/plugins/kit/open.zip")
        unknown = await http.head("/plugins/kit/nope.zip")
        allowed = await http.head("/plugins/kit/open.zip", headers=BEARER)

    assert known.status_code == unknown.status_code == 401
    assert allowed.status_code == 200


async def test_a_bearer_never_widens_an_opened_route(tmp_path):
    mcp, seen = server(tmp_path, public=True)

    bare = await fetch(mcp, "/plugins/kit/open.zip")
    signed = await fetch(mcp, "/plugins/kit/open.zip", BEARER)

    assert bare.status_code == signed.status_code == 200
    assert bare.content == signed.content
    nobody = {
        "key": False,
        "authorization": None,
        "principal": None,
        "token": None,
        "scope": None,
    }
    assert seen["view"] == [nobody, nobody]
    secret = await fetch(mcp, "/plugins/kit/secret.zip", BEARER)
    assert secret.status_code == 404
    assert secret.json() == {"error": "not_found", "detail": None}


async def test_no_kept_archive_holds_the_bearer(tmp_path):
    mcp, seen = server(tmp_path, public=True)

    signed = await fetch(mcp, "/plugins/kit/open.zip", BEARER)

    assert seen["rewriter"] == [(None, None)]
    assert members(signed)["skills/o/SKILL.md"].endswith(b"\nseen: None None\n")
    assert not any(b"s3cret" in body for body in members(signed).values())
    assert (await fetch(mcp, "/plugins/kit/open.zip")).content == signed.content


def telling(tmp_path) -> QuickMCP:
    """``kit`` at a checked route, ``/checked``, and an opened one, ``/opened``, with a
    rewriter that writes who asks into its skill, and no view, so no view key tells
    one caller from another."""
    mcp = QuickMCP("t", components=[TokenAuth()], environ={"AUTH_TOKEN": "s3cret"})
    root = write(
        tmp_path / "kit",
        {
            ".claude-plugin/plugin.json": json.dumps({"name": "kit"}),
            "skills/s/SKILL.md": skill("s"),
        },
    )
    mcp.add_plugin(root, namespace="kit")

    def rewriter(site, text: str) -> str:
        who = getattr(principal(), "subject", None)
        sent = get_http_request().headers.get("authorization")
        return f"{text}\nseen: {who} {sent}\n"

    mcp.add_rewriter(rewriter)
    mcp.serve_bundles("/checked")
    mcp.serve_bundles("/opened", public=True)
    return mcp


SEEN_BY_ADMIN = "\nseen: admin Bearer s3cret\n"
SEEN_BY_NOBODY = "\nseen: None None\n"


def told(response) -> str:
    return members(response)["skills/s/SKILL.md"].decode()


async def read_signed_in(running) -> str:
    async with running.client(headers=BEARER) as client:
        [content] = await client.read_resource("skill://kit/s/SKILL.md")
    return content.text


async def test_an_opened_route_never_serves_a_checked_routes_build(tmp_path):
    async with (
        asgi_server(telling(tmp_path).server) as running,
        running.http_client() as http,
    ):
        checked = await http.get("/checked/kit/kit.zip", headers=BEARER)
        opened = await http.get("/opened/kit/kit.zip")

    assert told(checked).endswith(SEEN_BY_ADMIN)
    assert told(opened) == skill("s") + SEEN_BY_NOBODY


async def test_an_opened_route_never_serves_a_build_made_over_mcp(tmp_path):
    async with (
        asgi_server(telling(tmp_path).server) as running,
        running.http_client() as http,
    ):
        assert (await read_signed_in(running)).endswith(SEEN_BY_ADMIN)
        opened = await http.get("/opened/kit/kit.zip")

    assert told(opened) == skill("s") + SEEN_BY_NOBODY


async def test_a_signed_in_request_never_gets_an_opened_routes_build(tmp_path):
    async with (
        asgi_server(telling(tmp_path).server) as running,
        running.http_client() as http,
    ):
        opened = await http.get("/opened/kit/kit.zip")
        checked = await http.get("/checked/kit/kit.zip", headers=BEARER)
        over_mcp = await read_signed_in(running)

    assert told(opened) == skill("s") + SEEN_BY_NOBODY
    assert told(checked).endswith(SEEN_BY_ADMIN)
    assert over_mcp.endswith(SEEN_BY_ADMIN)


async def test_an_opened_routes_own_build_is_kept(tmp_path):
    mcp = telling(tmp_path)
    built = []
    mcp.add_rewriter(lambda site, text: built.append(site.path) or text)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        for headers in (None, BEARER, None):
            await http.get("/opened/kit/kit.zip", headers=headers)

    assert built.count("skills/s/SKILL.md") == 1


async def test_a_bad_bearer_on_an_opened_route_is_nobody(tmp_path):
    mcp, _ = server(tmp_path, public=True)

    bare = await fetch(mcp, "/plugins/kit/open.zip")
    bad = await fetch(mcp, "/plugins/kit/open.zip", {"Authorization": "Bearer nope"})

    assert bad.status_code == 200
    assert bad.content == bare.content


async def test_the_rest_of_the_request_is_read_as_sent(tmp_path):
    mcp, seen = server(tmp_path, public=True)

    await fetch(mcp, "/plugins/kit/open.zip", {**BEARER, "X-Scope": "a"})

    assert seen["view"][0]["scope"] == "a"


async def test_without_sign_in_an_opened_route_reads_what_is_sent(tmp_path):
    mcp, seen = server(tmp_path, signed_in=False, public=True)

    await fetch(mcp, "/plugins/kit/open.zip", {"Authorization": "Bearer x"})

    assert seen["view"][0]["authorization"] == "Bearer x"


async def test_fastmcp_still_keeps_the_request_where_we_swap_it():
    """The opened route swaps the request in FastMCP 4.2.11's private
    ``fastmcp.server.http._current_http_request`` (BND-17). This fails if FastMCP moves
    it, or stops reading it in the ``get_http_request`` this package uses."""
    var = fastmcp.server.http._current_http_request
    mcp = QuickMCP("t", config={})

    @mcp.custom_route("/swap", methods=["GET"])
    async def swap(request: Request) -> JSONResponse:
        mine = Request({**request.scope, "path": "/mine"}, request.receive)
        token = var.set(mine)
        try:
            return JSONResponse({"swapped": get_http_request() is mine})
        finally:
            var.reset(token)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        assert (await http.get("/swap")).json() == {"swapped": True}
    found = fastmcp.server.dependencies.get_http_request
    assert kubed.mcp.request.get_http_request is found
    assert kubed.mcp._signin.get_http_request is found
