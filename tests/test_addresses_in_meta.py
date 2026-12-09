"""A prompt's and an agent's resource address in ``_meta`` (PLUG-84, PLUG-85): on each
``prompts/list`` row, ``agents/list`` card and ``agents/get``, and so on their index
rows."""

from __future__ import annotations

import json

import pytest
from fastmcp import Client
from fastmcp.prompts import Prompt
from gateway_server import kit, over_http
from plugin_server import agent_md, command_md, served, write
from skill_server import read_directory, read_json, request

from kubed.mcp import QuickMCP
from kubed.mcp.agents import META_KEY as AGENT_KEY
from kubed.mcp.prompts import META_KEY as PROMPT_KEY

pytestmark = pytest.mark.unit

ASK = "prompt://lib/ask.md"
SCOUT = "agent://lib/scout.md"


def ultrapowers(tmp_path) -> QuickMCP:
    root = write(
        tmp_path / "ultrapowers",
        {
            ".claude-plugin/plugin.json": json.dumps({"name": "ultrapowers"}),
            "commands/spec-approved.md": (
                "---\ndescription: Approve.\nargument-hint: <topic>\narguments:\n"
                "- name: topic\n  required: true\n---\nApprove {{ topic }}.\n"
            ),
            "agents/review/reviewer.md": agent_md("reviewer", "Reviews."),
        },
    )
    return served((root, "superpowers/ultrapowers"))


async def listed_prompts(client) -> dict[str, dict]:
    """Each listed prompt's ``_meta``, by name."""
    return {p.name: p.meta for p in await client.list_prompts()}


@pytest.mark.parametrize("rewritten", [False, True], ids=["as-read", "rewritten"])
async def test_a_listed_prompt_carries_its_address(tmp_path, rewritten):
    mcp = ultrapowers(tmp_path)
    if rewritten:
        mcp.add_rewriter(lambda site, text: text.replace("Approve", "Accept"))
    uri = "prompt://superpowers/ultrapowers/spec-approved.md"
    async with Client(mcp.server) as client:
        meta = (await listed_prompts(client))["superpowers_spec-approved"]
        (row,) = await read_json(client, "prompt://superpowers/ultrapowers/_index.json")
    assert meta[PROMPT_KEY] == {
        "name": "superpowers_spec-approved",
        "arguments": [{"name": "topic", "required": True}],
        "argument-hint": "<topic>",
        "uri": uri,
        "uriTemplate": f"{uri}{{?arguments}}",
    }
    assert row["_meta"] == {PROMPT_KEY: meta[PROMPT_KEY]}


async def test_an_agent_carries_its_address_listed_and_got(tmp_path):
    uri = "agent://superpowers/ultrapowers/review/reviewer.md"
    async with Client(ultrapowers(tmp_path).server) as client:
        (card,) = (await request(client, "agents/list"))["agents"]
        got = await request(client, "agents/get", name="superpowers_review_reviewer")
        (row,) = await read_json(
            client, "agent://superpowers/ultrapowers/review/_index.json"
        )
    assert card["_meta"] == {AGENT_KEY: {"uri": uri}}
    assert got["_meta"][AGENT_KEY]["uri"] == uri
    assert row["_meta"][AGENT_KEY]["uri"] == uri
    assert list(row["_meta"][AGENT_KEY]) == ["name", "frontmatter", "skills", "uri"]


async def test_a_renamed_agents_uri_is_its_served_names(tmp_path):
    roots = [
        write(
            tmp_path / name,
            {
                ".claude-plugin/plugin.json": json.dumps({"name": name}),
                "agents/review.md": agent_md("review"),
            },
        )
        for name in ("alpha", "beta")
    ]
    async with Client(served((roots[0], None), (roots[1], None)).server) as client:
        cards = (await request(client, "agents/list"))["agents"]
        got = await request(client, "agents/get", name="review@beta")
    assert [(c["name"], c["_meta"][AGENT_KEY]["uri"]) for c in cards] == [
        ("review", "agent://t/review.md"),
        ("review@beta", "agent://t/review@beta.md"),
    ]
    assert got["_meta"][AGENT_KEY]["uri"] == "agent://t/review@beta.md"


async def test_a_servers_own_prompt_has_no_address(tmp_path):
    mcp = served((write(tmp_path / "p", {"commands/x.md": command_md()}), "kit"))

    @mcp.prompt
    def own() -> str:
        return "Mine."

    async with Client(mcp.server) as client:
        meta = await listed_prompts(client)
    assert PROMPT_KEY not in (meta["own"] or {})
    assert meta["kit_x"][PROMPT_KEY]["uri"] == "prompt://kit/x.md"


async def test_a_readers_prompt_keeps_its_own_meta_beside_the_address(tmp_path):
    mcp = QuickMCP("t")
    mcp.command_reader(
        lambda text, path, name, plugin: Prompt.from_function(
            lambda: "x", name=name, meta={"io.example/own": 1}
        )
    )
    mcp.add_plugin(write(tmp_path / "p", {"commands/x.md": "Body.\n"}), namespace="kit")
    async with Client(mcp.server) as client:
        meta = (await listed_prompts(client))["kit_x"]
    assert meta["io.example/own"] == 1
    assert meta[PROMPT_KEY] == {
        "name": "kit_x",
        "arguments": [],
        "uri": "prompt://kit/x.md",
        "uriTemplate": "prompt://kit/x.md{?arguments}",
    }


async def test_the_template_is_in_no_template_listing(tmp_path):
    async with Client(ultrapowers(tmp_path).server) as client:
        assert await client.list_resource_templates() == []


async def test_behind_a_prefix_the_address_is_structured_and_the_index_text(tmp_path):
    # GW-8: never prefixed in a protocol result; GW-5: prefixed in _index.json's text.
    async with over_http(kit(tmp_path), header="kb+") as client:
        prompts = await listed_prompts(client)
        (card,) = (await request(client, "agents/list"))["agents"]
        got = await request(client, "agents/get", name="lib_scout")
        rows = (await read_directory(client, uri="kb+prompt://lib"))["resources"]
        agents = (await read_directory(client, uri="kb+agent://lib"))["resources"]
        prompt_index = await request(
            client, "resources/read", uri="kb+prompt://lib/_index.json"
        )
        agent_index = await request(
            client, "resources/read", uri="kb+agent://lib/_index.json"
        )
    assert prompts["lib_ask"][PROMPT_KEY]["uri"] == ASK
    assert prompts["lib_ask"][PROMPT_KEY]["uriTemplate"] == f"{ASK}{{?arguments}}"
    assert card["_meta"][AGENT_KEY]["uri"] == SCOUT
    assert got["_meta"][AGENT_KEY]["uri"] == SCOUT
    assert rows[0]["_meta"][PROMPT_KEY]["uri"] == ASK
    assert agents[0]["_meta"][AGENT_KEY]["uri"] == SCOUT
    (indexed,) = json.loads(prompt_index["contents"][0]["text"])
    assert indexed["_meta"][PROMPT_KEY]["uri"] == f"kb+{ASK}"
    assert indexed["_meta"][PROMPT_KEY]["uriTemplate"] == f"kb+{ASK}{{?arguments}}"
    (indexed,) = json.loads(agent_index["contents"][0]["text"])
    assert indexed["_meta"][AGENT_KEY]["uri"] == f"kb+{SCOUT}"
