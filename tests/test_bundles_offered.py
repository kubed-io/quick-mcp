"""What each caller is listed in a marketplace, and an archive that fails (BND-2,
BND-15, BND-17)."""

from __future__ import annotations

import json
import logging

import pytest
from bundle_server import (
    BEARER,
    MARKETPLACE,
    fetch,
    kit_server,
    members,
    sha256,
    signed_server,
    telling,
)
from fastmcp.utilities.tests import asgi_server
from mcp.shared.exceptions import MCPError
from plugin_server import agent_md, command_md, skill, write

from kubed.mcp import QuickMCP
from kubed.mcp.plugins import View
from kubed.mcp.request import get_http_request

NOT_FOUND = {"error": "not_found", "detail": None}
INTERNAL = {"error": "internal", "detail": None}
PREFIX = {"X-MCP-Resource-Prefix": "kb+"}


async def offered(http, base, library, names, headers=None, query="") -> dict[str, str]:
    """What the marketplace lists, by name, once it is exactly those of ``names`` whose
    archive the same request is served, each with that archive's digest."""
    found = await http.get(
        f"{base}/{library}/.claude-plugin/marketplace.json{query}", headers=headers
    )
    assert found.status_code == 200
    listed = {p["name"]: p["source"]["sha256"] for p in found.json()["plugins"]}
    served = {}
    for name in names:
        archive = await http.get(f"{base}/{library}/{name}.zip{query}", headers=headers)
        if archive.status_code == 200:
            served[name] = sha256(archive)
    assert listed == served
    return listed


def add(mcp, tmp_path, name, namespace="kit", files=None):
    root = write(
        tmp_path / name,
        {
            ".claude-plugin/plugin.json": json.dumps({"name": name}),
            f"skills/{name}/SKILL.md": skill(name),
            **(files or {}),
        },
    )
    mcp.add_plugin(root, namespace=namespace)


def two(tmp_path, files=None) -> QuickMCP:
    """``alpha`` and ``beta`` under ``kit``, with ``files`` written into ``beta``."""
    mcp = QuickMCP("t", config={})
    add(mcp, tmp_path, "alpha")
    add(mcp, tmp_path, "beta", files=files)
    mcp.serve_bundles()
    return mcp


def errors(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "kubed.mcp.bundles" and r.levelno == logging.ERROR
    ]


async def test_a_scope_lists_what_it_serves(tmp_path):
    mcp = two(tmp_path)
    add(mcp, tmp_path, "demo", namespace="demo")

    @mcp.plugin_view
    def view():
        scope = get_http_request().query_params.get("scope")
        return View(scope, lambda plugin: scope != "a" or plugin.name == "alpha")

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        names = ["alpha", "beta"]
        scoped = await offered(http, "/plugins", "kit", names, query="?scope=a")
        every = await offered(http, "/plugins", "kit", names)
        document = await http.get(f"{MARKETPLACE}?scope=a")
        left_out, unknown = [
            await http.get(f"/plugins/{name}/.claude-plugin/marketplace.json?scope=a")
            for name in ("demo", "nope")
        ]

    assert list(scoped) == ["alpha"] and list(every) == names
    assert "beta" not in document.text
    assert left_out.status_code == unknown.status_code == 404
    assert left_out.json() == unknown.json() == NOT_FOUND
    assert left_out.content == unknown.content
    left_out.headers.pop("date", None), unknown.headers.pop("date", None)
    assert left_out.headers == unknown.headers


async def test_a_marketplace_is_checked_unless_opened(tmp_path):
    mcp, _ = signed_server(tmp_path)
    unknown = "/plugins/nope/.claude-plugin/marketplace.json"

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        for path in (MARKETPLACE, unknown):
            assert (await http.get(path)).status_code == 401
            assert (await http.head(path)).status_code == 401
        listed = await offered(http, "/plugins", "kit", ["open", "secret"], BEARER)

    assert list(listed) == ["open", "secret"]


async def test_a_bearer_never_widens_an_opened_marketplace(tmp_path):
    mcp, _ = signed_server(tmp_path, public=True)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        documents = []
        for headers in (BEARER, {"Authorization": "Bearer nope"}, None):
            listed = await offered(http, "/plugins", "kit", ["open", "secret"], headers)
            assert list(listed) == ["open"]
            documents.append((await http.get(MARKETPLACE, headers=headers)).text)

    assert documents[0] == documents[1] == documents[2]
    assert "s3cret" not in documents[0]


@pytest.mark.parametrize("first", ["marketplace", "archive", "mcp"])
async def test_an_opened_marketplace_never_lists_a_checked_build(tmp_path, first):
    async with (
        asgi_server(telling(tmp_path).server) as running,
        running.http_client() as http,
    ):
        if first == "marketplace":
            r = await http.get(
                "/checked/kit/.claude-plugin/marketplace.json", headers=BEARER
            )
            assert r.status_code == 200
        elif first == "archive":
            r = await http.get("/checked/kit/kit.zip", headers=BEARER)
            assert r.status_code == 200
        else:
            async with running.client(headers=BEARER) as client:
                await client.read_resource("skill://kit/s/SKILL.md")
        opened = await offered(http, "/opened", "kit", ["kit"])
        archive = await http.get("/opened/kit/kit.zip")
        checked = await offered(http, "/checked", "kit", ["kit"], BEARER)

    assert opened["kit"] == sha256(archive) != checked["kit"]
    assert not any(b"s3cret" in body for body in members(archive).values())


async def test_a_signed_in_marketplace_never_lists_an_opened_build(tmp_path):
    async with (
        asgi_server(telling(tmp_path).server) as running,
        running.http_client() as http,
    ):
        opened = await offered(http, "/opened", "kit", ["kit"])
        checked = await offered(http, "/checked", "kit", ["kit"], BEARER)
        archive = await http.get("/checked/kit/kit.zip", headers=BEARER)

    assert checked["kit"] == sha256(archive) != opened["kit"]
    told = members(archive)["skills/s/SKILL.md"]
    assert told.endswith(b"\nseen: admin Bearer s3cret\n")


@pytest.mark.parametrize(
    "order", [("/plugins", "/opened"), ("/opened", "/plugins")], ids=["checked", "open"]
)
async def test_each_route_lists_its_own_callers_plugins(tmp_path, order):
    mcp, _ = signed_server(tmp_path)
    mcp.serve_bundles("/opened", public=True)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        listed = {
            base: await offered(http, base, "kit", ["open", "secret"], BEARER)
            for base in order
        }

    assert list(listed["/plugins"]) == ["open", "secret"]
    assert list(listed["/opened"]) == ["open"]
    assert listed["/plugins"]["open"] != listed["/opened"]["open"]


async def test_a_prefix_lists_its_own_digests(tmp_path):
    mcp = kit_server(
        tmp_path,
        {
            "commands/go.md": command_md(),
            "agents/check.md": agent_md("check") + "Run prompt://kit/go.md\n",
        },
    )

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        prefixed = await offered(http, "/plugins", "kit", ["kit"], PREFIX)
        plain = await offered(http, "/plugins", "kit", ["kit"])

    assert prefixed["kit"] != plain["kit"]


async def test_the_view_runs_once_for_a_marketplace(tmp_path):
    mcp = two(tmp_path)
    calls = []

    @mcp.plugin_view
    def view():
        calls.append(1)
        return View("all", lambda plugin: True)

    assert len((await fetch(mcp, MARKETPLACE)).json()["plugins"]) == 2
    assert len(calls) == 1


def failing(mcp, *paths):
    def rewriter(site, text):
        if site.plugin.name in paths:
            raise RuntimeError("no")
        return text

    mcp.add_rewriter(rewriter)


async def left_out(mcp, caplog):
    """``beta`` is not listed, and its failure is logged once however often asked."""
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        found = await http.get(MARKETPLACE)
        [logged] = errors(caplog)
        again = await http.get(MARKETPLACE)
        archive = await http.get("/plugins/kit/beta.zip")

    assert found.status_code == again.status_code == 200
    assert [p["name"] for p in found.json()["plugins"]] == ["alpha"]
    assert "beta" not in found.text
    assert archive.status_code == 500
    assert "kit/beta.zip" in logged
    assert errors(caplog) == [logged]


async def test_a_failed_archive_is_left_out(tmp_path, caplog):
    mcp = two(tmp_path)
    failing(mcp, "beta")

    await left_out(mcp, caplog)


async def test_an_unsafe_path_is_left_out(tmp_path, caplog):
    mcp = two(tmp_path, {"agents/a\\..\\b.md": agent_md("ok")})

    await left_out(mcp, caplog)


async def test_a_library_whose_archives_all_fail_is_empty(tmp_path):
    mcp = two(tmp_path)
    failing(mcp, "alpha", "beta")

    found = await fetch(mcp, MARKETPLACE)

    assert found.status_code == 200
    assert found.json()["plugins"] == []


@pytest.mark.parametrize(
    "error",
    [MCPError(code=-32001, message="kit is hidden"), RuntimeError("kit is hidden")],
    ids=["MCPError", "RuntimeError"],
)
async def test_a_failed_view_fails_the_marketplace(tmp_path, caplog, error):
    mcp = two(tmp_path)

    @mcp.plugin_view
    def view():
        raise error

    found = await fetch(mcp, MARKETPLACE)

    assert found.status_code == 500
    assert found.json() == INTERNAL
    [logged] = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert "kit is hidden" in logged
