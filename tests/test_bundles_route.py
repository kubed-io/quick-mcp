"""The archive route: ``serve_bundles`` and what ``GET <path>/<library>/<plugin>.zip``
answers (BND-1, BND-2, BND-7)."""

from __future__ import annotations

import io
import json
import os
import shutil
import zipfile

import pytest
from bundle_server import fetch, members
from plugin_server import DEMO, served

from kubed.mcp.plugins import View


def demo_server():
    mcp = served((DEMO, None))
    mcp.serve_bundles()
    return mcp


async def test_a_plugin_is_served_as_a_zip():
    r = await fetch(demo_server(), "/plugins/t/demo.zip")

    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert json.loads(members(r)[".claude-plugin/plugin.json"]) == {
        "name": "demo",
        "description": "A small plugin for the plugin tests.",
    }


async def test_the_route_is_described():
    paths = (await fetch(demo_server(), "/openapi.json")).json()["paths"]

    get = paths["/plugins/{library}/{plugin}.zip"]["get"]
    assert "application/zip" in get["responses"]["200"]["content"]
    assert {"404", "500"} <= set(get["responses"])


async def test_the_path_is_the_callers():
    mcp = served((DEMO, None))
    mcp.serve_bundles("/local")

    assert (await fetch(mcp, "/local/t/demo.zip")).status_code == 200
    assert (await fetch(mcp, "/plugins/t/demo.zip")).status_code == 404
    with pytest.raises(ValueError):
        served((DEMO, None)).serve_bundles("local")


async def test_an_unknown_plugin_is_not_found():
    mcp = demo_server()

    for path in ("/plugins/t/nope.zip", "/plugins/nope/demo.zip"):
        r = await fetch(mcp, path)
        assert r.status_code == 404
        assert r.json() == {"error": "not_found", "detail": None}


async def test_the_archive_is_deterministic():
    mcp = demo_server()
    first = await fetch(mcp, "/plugins/t/demo.zip")
    second = await fetch(mcp, "/plugins/t/demo.zip")

    assert first.content == second.content
    names = list(members(first))
    assert names == sorted(names)
    with zipfile.ZipFile(io.BytesIO(first.content)) as archive:
        for info in archive.infolist():
            assert info.date_time == (1980, 1, 1, 0, 0, 0)
            assert info.external_attr == 0o100644 << 16
            assert info.compress_type == zipfile.ZIP_DEFLATED
            assert not info.filename.endswith("/")


async def test_two_servers_give_the_same_bytes(tmp_path):
    root = tmp_path / "demo"
    shutil.copytree(DEMO, root)
    before = await fetch(_serving(root), "/plugins/t/demo.zip")
    for path in root.rglob("*"):
        os.utime(path, (1_000_000_000, 1_000_000_000))
    after = await fetch(_serving(root), "/plugins/t/demo.zip")

    assert before.content == after.content


def _serving(root):
    mcp = served((root, None))
    mcp.serve_bundles()
    return mcp


async def test_the_view_runs_once_per_request():
    mcp = demo_server()
    calls = []

    @mcp.plugin_view
    def view():
        calls.append(1)
        return View("all", lambda plugin: True)

    assert (await fetch(mcp, "/plugins/t/demo.zip")).status_code == 200
    assert len(calls) == 1
