"""Connections: the registry by URL prefix (CON-2 to CON-4, CON-9, ENT-14)."""

from __future__ import annotations

import sys

import pytest
from entrypoint_dists import dist, fake_modules, installed  # noqa: F401
from fastmcp import Client

from kubed.mcp import Connection, Connections, Inject, QuickMCP
from kubed.mcp._connections import PROVIDERS

pytestmark = pytest.mark.unit


class One:
    def read(self, connection: Connection, url: str) -> str:
        return "one"


def server() -> QuickMCP:
    return QuickMCP("t", config={})


def test_the_longest_prefix_wins():
    mcp = server()
    mcp.add_connection("github://", settings="a")
    added = mcp.add_connection("github://org-b/", settings="b")
    assert added == Connection("github://org-b/", "b", None)
    assert mcp.connections.find("github://org-b/repo") is added
    assert mcp.connections.find("github://org-a/repo").settings == "a"
    assert mcp.connections.find("gh://x") is None


def test_case_is_matched_as_con_2_says():
    mcp = server()
    flows = mcp.add_connection("https://flows.example.com/", settings="f")
    org = mcp.add_connection("github://org-b/", settings="b")
    find = mcp.connections.find
    assert find("HTTPS://Flows.Example.com/x") is flows
    assert find("https://flows.example.com.example.net/x") is None
    assert find("https://flows.example.com:8443/x") is None
    assert find("https://u:p@flows.example.com/x") is None
    assert find("GITHUB://org-b/x") is org
    assert find("github://ORG-B/x") is None


def test_the_built_ins_are_always_there():
    find = server().connections.find
    assert find("env://X") == Connection("env://", None, None)
    assert find("file:///t").prefix == "file://"


@pytest.mark.parametrize(
    "prefix, provider, text",
    [
        (
            "user:pw@host/",
            None,
            "***@host/: a connection's prefix starts with a scheme and ://",
        ),
        ("op://vault", None, "op://vault: a connection's prefix ends in /"),
        (
            "GitHub://org-a/",
            None,
            "GitHub://org-a/: a connection is already registered as github://org-a/",
        ),
        (
            "https://user:pw@flows.example.com/",
            None,
            "https://***@flows.example.com/: a connection is already registered as "
            "https://***@flows.example.com/",
        ),
        ("env://", None, "env://: env:// and file:// are kubed-mcp's own connections"),
        (
            "FILE://secrets/",
            None,
            "FILE://secrets/: env:// and file:// are kubed-mcp's own connections",
        ),
        (
            "op://",
            "nope",
            "no provider 'nope' in providers.mcp.kubed.io (installed: none)",
        ),
    ],
)
def test_add_connection_refuses(prefix, provider, text):
    mcp = server()
    mcp.add_connection("github://org-a/", settings="a")
    mcp.add_connection("https://user:pw@flows.example.com/", settings="f")
    with pytest.raises(ValueError) as caught:
        mcp.add_connection(prefix, settings="x", provider=provider)
    assert str(caught.value) == text
    found = mcp.connections.find(f"{prefix}x")
    assert found is None or found.settings != "x"


def test_an_unknown_provider_lists_the_group(tmp_path, monkeypatch, fake_modules):  # noqa: F811
    # A provider installed whose module would fail to import, read afresh (ENT-3).
    prefix = dist(
        tmp_path,
        "demo-broken",
        PROVIDERS.name,
        {"broken": "@broken:Broken"},
        broken="raise RuntimeError('imported')\n",
    )
    installed(monkeypatch, tmp_path)
    monkeypatch.setattr(PROVIDERS, "_points", None)
    with PROVIDERS.add("one", One), pytest.raises(ValueError) as caught:
        server().add_connection("op://", settings=None, provider="nope")
    assert str(caught.value) == (
        "no provider 'nope' in providers.mcp.kubed.io (installed: broken, one)"
    )
    assert f"{prefix}broken" not in sys.modules


async def test_connections_is_injectable():
    mcp = server()

    @mcp.tool
    def same(connections: Inject[Connections]) -> bool:
        return connections is mcp.connections

    async with Client(mcp.server) as client:
        assert (await client.call_tool("same", {})).data is True


async def _served(mcp: QuickMCP) -> tuple[list[str], list[str], list[str]]:
    async with Client(mcp.server) as client:
        return (
            sorted(t.name for t in await client.list_tools()),
            sorted(str(r.uri) for r in await client.list_resources()),
            sorted(t.uri_template for t in await client.list_resource_templates()),
        )


async def test_a_connection_serves_nothing():
    bare = await _served(server())
    mcp = server()
    mcp.add_connection("op://", settings={"token": "t"})
    mcp.add_connection("https://flows.example.com/", settings="f")
    assert await _served(mcp) == bare
