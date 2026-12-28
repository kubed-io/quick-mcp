"""A library's marketplace: the document and the archives it names (BND-5, BND-8)."""

from __future__ import annotations

import json
import os
import shutil

import pytest
from bundle_server import MARKETPLACE, counted, fetch, kit_server, sha256
from fastmcp.utilities.tests import asgi_server
from plugin_server import skill, write
from starlette.requests import Request

from kubed.mcp import QuickMCP
from kubed.mcp._bundles import address

FILES = {"skills/s/SKILL.md": skill("s")}
ZIP = "/plugins/kit/kit.zip"
NOT_FOUND = {"error": "not_found", "detail": None}


def plugin_root(path, name, body="Body."):
    return write(
        path,
        {
            ".claude-plugin/plugin.json": json.dumps({"name": name}),
            f"skills/{name}/SKILL.md": skill(name),
            f"skills/{name}/notes.md": body,
        },
    )


def versions(response):
    return {p["name"]: p["version"] for p in response.json()["plugins"]}


async def test_a_library_is_a_marketplace(tmp_path):
    mcp = kit_server(tmp_path, FILES)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        found = await http.get(MARKETPLACE)
        archive = await http.get(ZIP)

    digest = sha256(archive)
    assert found.status_code == 200
    assert found.headers["content-type"] == "application/json"
    assert found.headers["cache-control"] == "no-store"
    assert found.json() == {
        "name": "kit",
        "owner": {"name": "t"},
        "plugins": [
            {
                "name": "kit",
                "description": "The kit plugin.",
                "version": digest[:12],
                "source": {
                    "source": "archive",
                    "url": "http://127.0.0.1/plugins/kit/kit.zip",
                    "sha256": digest,
                },
            }
        ],
    }


async def test_a_plugin_with_no_description_has_none(tmp_path):
    mcp = QuickMCP("t", config={})
    mcp.add_plugin(plugin_root(tmp_path / "kit", "kit"), namespace="kit")
    mcp.serve_bundles()

    found = await fetch(mcp, MARKETPLACE)

    [listed] = found.json()["plugins"]
    assert "description" not in listed


async def test_the_plugins_are_in_the_order_served(tmp_path):
    mcp = QuickMCP("t", config={})
    mcp.add_plugin(plugin_root(tmp_path / "beta", "beta"), namespace="kit")
    mcp.add_plugin(plugin_root(tmp_path / "alpha", "alpha"), namespace="kit/tools")
    mcp.add_plugin(plugin_root(tmp_path / "demo", "demo"))
    mcp.serve_bundles()

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        kit = await http.get(MARKETPLACE)
        own = await http.get("/plugins/t/.claude-plugin/marketplace.json")

    assert [p["name"] for p in kit.json()["plugins"]] == ["beta", "alpha"]
    assert [p["name"] for p in own.json()["plugins"]] == ["demo"]


async def test_the_owner_is_the_servers_unless_given(tmp_path):
    owner = {"name": "Kit", "url": "https://example.com"}
    mcp = kit_server(tmp_path, FILES, owner=owner)
    owner["name"] = "changed"

    found = await fetch(mcp, MARKETPLACE)

    assert found.json()["owner"] == {"name": "Kit", "url": "https://example.com"}


@pytest.mark.parametrize("owner", [{}, {"name": ""}])
def test_an_owner_without_a_name_is_refused(owner):
    with pytest.raises(ValueError, match="owner"):
        QuickMCP("t", config={}).serve_bundles(owner=owner)


async def test_the_query_travels_to_the_archive(tmp_path):
    mcp = kit_server(tmp_path, FILES)

    found = await fetch(mcp, f"{MARKETPLACE}?scope=a%20b&x=1")

    [listed] = found.json()["plugins"]
    assert listed["source"]["url"].endswith("/kit.zip?scope=a%20b&x=1")


def test_a_byte_a_query_may_not_hold_is_encoded():
    request = Request(
        {
            "type": "http",
            "scheme": "https",
            "headers": [(b"host", b"example.com")],
            "query_string": b'a="b c"&d=%2F&e=100%&f=\xc3\xa9',
        }
    )

    url = address.of(request, "/plugins").archive("kit", "kit")

    assert url == (
        "https://example.com/plugins/kit/kit.zip?a=%22b%20c%22&d=%2F&e=100%25&f=%C3%A9"
    )


async def test_the_version_changes_only_with_the_bytes(tmp_path):
    mcp = QuickMCP("t", config={})
    alpha = mcp.add_plugin(plugin_root(tmp_path / "alpha", "alpha"), namespace="kit")
    mcp.add_plugin(plugin_root(tmp_path / "beta", "beta"), namespace="kit")
    mcp.serve_bundles()

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        first = versions(await http.get(MARKETPLACE))

        changed = plugin_root(tmp_path / "beta2", "beta", body="Other.")
        staging = mcp.plugin_set()
        staging.keep(alpha)
        staging.add(changed, namespace="kit")
        mcp.serve(staging)
        second = versions(await http.get(MARKETPLACE))

        staging = mcp.plugin_set()
        for name, root in (("alpha", tmp_path / "alpha"), ("beta", changed)):
            copy = shutil.copytree(root, tmp_path / "copies" / name)
            for file in copy.rglob("*"):
                os.utime(file, (1_000_000_000, 1_000_000_000))
            staging.add(copy, namespace="kit")
        mcp.serve(staging)
        third = versions(await http.get(MARKETPLACE))

    assert second["alpha"] == first["alpha"]
    assert second["beta"] != first["beta"]
    assert third == second


async def test_a_new_set_makes_the_old_digest_wrong(tmp_path):
    mcp = kit_server(tmp_path, FILES)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        before = await http.get(MARKETPLACE)
        changed = write(
            tmp_path / "changed",
            {
                ".claude-plugin/plugin.json": json.dumps({"name": "kit"}),
                "skills/s/SKILL.md": skill("s"),
                "skills/s/notes.md": "New.",
            },
        )
        staging = mcp.plugin_set()
        staging.add(changed, namespace="kit")
        mcp.serve(staging)
        archive = await http.get(ZIP)

    [listed] = before.json()["plugins"]
    assert archive.status_code == 200
    assert listed["source"]["sha256"] != sha256(archive)


async def test_a_marketplace_and_its_archive_share_one_build(tmp_path, monkeypatch):
    counting = counted(monkeypatch)
    mcp = kit_server(tmp_path, FILES)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        first = await http.get(MARKETPLACE)
        await http.get(ZIP)
        second = await http.get(MARKETPLACE)

    assert first.json() == second.json()
    assert counting.calls == 1


async def test_an_unknown_library_is_not_found(tmp_path):
    mcp = kit_server(tmp_path, FILES)

    found = await fetch(mcp, "/plugins/nope/.claude-plugin/marketplace.json")

    assert (found.status_code, found.json()) == (404, NOT_FOUND)


async def test_the_marketplace_is_described(tmp_path):
    mcp = kit_server(tmp_path, FILES)

    found = await fetch(mcp, "/openapi.json")

    path = "/plugins/{library}/.claude-plugin/marketplace.json"
    answers = found.json()["paths"][path]["get"]["responses"]
    assert "application/json" in answers["200"]["content"]
    assert {"400", "404", "500"} <= set(answers)
