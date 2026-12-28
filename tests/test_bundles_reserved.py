"""A library whose name Claude Code keeps for itself is not offered (BND-5)."""

from __future__ import annotations

import json
import logging

import pytest
from fastmcp.utilities.tests import asgi_server
from plugin_server import write

from kubed.mcp import QuickMCP


def server(tmp_path, library: str) -> QuickMCP:
    mcp = QuickMCP("t", config={})
    for name, namespace in (("alpha", library), ("beta", "kit")):
        root = write(
            tmp_path / name,
            {".claude-plugin/plugin.json": json.dumps({"name": name})},
        )
        mcp.add_plugin(root, namespace=namespace)
    mcp.serve_bundles()
    return mcp


def marketplace(library: str) -> str:
    return f"/plugins/{library}/.claude-plugin/marketplace.json"


@pytest.mark.parametrize(
    "library",
    [
        "healthcare",
        "claude-code-plugins",
        "claude.code.plugins",
        "agent-skills.",
        "Healthcare",
        "inline",
        "Synced",
        "claude-plugin-directory",
        "official-claude",
        "claude-plugins-v2",
        "Anthropic-Official",
        "claudeai-kit",
        "claudeai.x",
        "toString",
    ],
)
async def test_a_reserved_library_is_left_out(tmp_path, caplog, library):
    caplog.set_level(logging.WARNING, logger="kubed.mcp.bundles")
    mcp = server(tmp_path, library)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        for path in (marketplace(library), f"/plugins/{library}/alpha.zip"):
            found = await http.get(path)
            assert found.status_code == 404, path
            assert found.json() == {"error": "not_found", "detail": None}, path
        for path in (marketplace("kit"), "/plugins/kit/beta.zip"):
            assert (await http.get(path)).status_code == 200, path

    assert [
        r.getMessage() for r in caplog.records if r.name == "kubed.mcp.bundles"
    ] == [
        f"bundles: library '{library}' is left out: Claude Code reserves its name "
        "for a marketplace"
    ]


@pytest.mark.parametrize(
    "library",
    ["claude-tools", "anthropic-kit", "agent_skills", "healthcare-kit", "tostring"],
)
async def test_a_name_that_only_looks_reserved_is_served(tmp_path, library):
    mcp = server(tmp_path, library)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        for path in (marketplace(library), f"/plugins/{library}/alpha.zip"):
            assert (await http.get(path)).status_code == 200, path
