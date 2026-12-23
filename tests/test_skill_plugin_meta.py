"""Each plugin skill names its plugin in ``_meta`` (PLUG-86): on its ``resources/list``
row and on its ``skills/list`` and ``skills/get`` entry, so a client can call it
``<plugin>:<skill>`` without guessing from its address."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastmcp import Client
from gateway_server import kit, over_http
from plugin_server import skill, write
from skill_server import BOTH, DEMO, request

from kubed.mcp import QuickMCP
from kubed.mcp.skills import META_KEY, load_skill, serve

pytestmark = pytest.mark.unit

STYLE = "skill://draw/style/SKILL.md"
UML = "skill://draw/modeling/uml/SKILL.md"
OWN = "skill://demo-skill/SKILL.md"


def plugin(tmp_path: Path, folder: str, name: str, skills: tuple[str, ...]) -> Path:
    """A plugin in ``folder`` whose manifest names it ``name``, with ``skills``."""
    files = {".claude-plugin/plugin.json": json.dumps({"name": name})}
    files |= {f"skills/{s}/SKILL.md": skill(s) for s in skills}
    return write(tmp_path / folder, files)


def two_plugins(tmp_path: Path, config: dict = BOTH) -> QuickMCP:
    """``drawio`` as its own library, ``modeling`` as a folder inside it, as kb lays
    out a library of two plugins; each plugin's folder named otherwise than it is."""
    mcp = QuickMCP("t", config=config)
    mcp.add_plugin(plugin(tmp_path, "one", "drawio", ("style",)), namespace="draw")
    mcp.add_plugin(
        plugin(tmp_path, "two", "modeling", ("uml",)), namespace="draw/modeling"
    )
    return mcp


async def rows(client) -> dict[str, dict | None]:
    """Each ``SKILL.md`` row's ``_meta``, by URI."""
    return {
        str(r.uri): r.meta
        for r in await client.list_resources()
        if str(r.uri).endswith("/SKILL.md")
    }


async def entries(client) -> dict[str, dict | None]:
    """Each ``skills/list`` entry's ``_meta``, by URI."""
    listed = (await request(client, "skills/list"))["skills"]
    return {e["uri"]: e.get("_meta") for e in listed}


@pytest.mark.parametrize("rewritten", [False, True], ids=["as-read", "rewritten"])
async def test_each_skill_names_its_plugin_listed_both_ways(tmp_path, rewritten):
    mcp = two_plugins(tmp_path)
    if rewritten:
        mcp.add_rewriter(lambda site, text: text.replace("skill.", "skill!"))
    async with Client(mcp.server) as client:
        listed_rows = await rows(client)
        listed_entries = await entries(client)
    for listing in (listed_rows, listed_entries):
        assert set(listing) == {STYLE, UML}
        assert listing[STYLE][META_KEY] == {"plugin": "drawio"}
        assert listing[UML][META_KEY] == {"plugin": "modeling"}


async def test_skills_get_names_the_plugin(tmp_path):
    async with Client(two_plugins(tmp_path).server) as client:
        got = await request(client, "skills/get", uri=UML)
    assert got["skill"]["_meta"] == {META_KEY: {"plugin": "modeling"}}


async def test_two_plugins_in_one_namespace_each_name_their_own(tmp_path):
    mcp = QuickMCP("t", config=BOTH)
    mcp.add_plugin(plugin(tmp_path, "a", "alpha", ("tidy",)), namespace="lib")
    mcp.add_plugin(plugin(tmp_path, "b", "beta", ("sweep",)), namespace="lib")
    async with Client(mcp.server) as client:
        listed_rows = await rows(client)
        listed_entries = await entries(client)
    for listing in (listed_rows, listed_entries):
        assert listing["skill://lib/tidy/SKILL.md"][META_KEY] == {"plugin": "alpha"}
        assert listing["skill://lib/sweep/SKILL.md"][META_KEY] == {"plugin": "beta"}


async def test_a_plugin_with_no_manifest_name_names_its_folder(tmp_path):
    root = write(tmp_path / "kit", {"skills/tidy/SKILL.md": skill("tidy")})
    mcp = QuickMCP("t", config=BOTH)
    mcp.add_plugin(root, namespace="lib")
    async with Client(mcp.server) as client:
        listed_rows = await rows(client)
        listed_entries = await entries(client)
    for listing in (listed_rows, listed_entries):
        assert listing["skill://lib/tidy/SKILL.md"][META_KEY] == {"plugin": "kit"}


async def test_a_servers_own_skill_names_no_plugin(tmp_path):
    mcp = two_plugins(tmp_path)
    serve(mcp.server, [load_skill(DEMO)])
    async with Client(mcp.server) as client:
        listed_rows = await rows(client)
        listed_entries = await entries(client)
        got = await request(client, "skills/get", uri=OWN)
    assert META_KEY not in (listed_rows[OWN] or {})
    assert META_KEY not in (listed_entries[OWN] or {})
    assert META_KEY not in (got["skill"].get("_meta") or {})
    assert listed_rows[STYLE][META_KEY] == {"plugin": "drawio"}
    assert listed_entries[STYLE][META_KEY] == {"plugin": "drawio"}


@pytest.mark.parametrize("via", ["mcp", "extension"])
async def test_each_delivery_mode_names_the_plugin_where_it_lists(tmp_path, via):
    config = {"delivery": {"via": via}}
    async with Client(two_plugins(tmp_path, config).server) as client:
        listing = await (rows(client) if via == "mcp" else entries(client))
    assert listing[STYLE][META_KEY] == {"plugin": "drawio"}


async def test_a_gateway_prefix_leaves_the_name_plain(tmp_path):  # GW-8
    guide = "skill://lib/guide/SKILL.md"
    async with over_http(kit(tmp_path, config=BOTH), header="kb+") as client:
        listed_rows = await rows(client)
        listed_entries = await entries(client)
        got = await request(client, "skills/get", uri=guide)
    assert listed_rows[guide][META_KEY] == {"plugin": "kit"}
    assert listed_entries[guide][META_KEY] == {"plugin": "kit"}
    assert got["skill"]["_meta"][META_KEY] == {"plugin": "kit"}
