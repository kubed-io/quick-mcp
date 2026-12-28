"""What an archive holds, laid out as Claude Code reads a plugin (BND-6, BND-12,
BND-13)."""

from __future__ import annotations

import json

import pytest
from bundle_server import fetch, kit_server, members
from fastmcp import Client
from plugin_server import agent_md, listed, skill, write

from kubed.mcp import QuickMCP

COMMAND = (
    "---\ndescription: Migrate.\ndisable-model-invocation: true\nuser-invocable: false\n"
    "arguments:\n- name: target\n  required: true\n---\nMigrate {{ target }}.\n"
)
LAID_OUT = {
    ".claude-plugin/plugin.json": json.dumps(
        {
            "name": "kit",
            "commands": ["./commands", "./extra/lone.md"],
            "agents": ["./agents/ops/check.md", "./more/solo.md"],
        }
    ),
    "skills/a/SKILL.md": skill("a"),
    "skills/a/references/x.md": "# x\n",
    "commands/db/migrate.md": COMMAND,
    "commands/go.prompt.md": "---\ndescription: Go.\n---\nGo.\n",
    "extra/lone.md": "---\ndescription: Lone.\n---\nAlone.\n",
    "agents/ops/check.md": agent_md("check"),
    "more/solo.md": agent_md("solo"),
}


async def test_skills_commands_and_agents_are_laid_out(tmp_path):
    r = await fetch(kit_server(tmp_path, LAID_OUT), "/plugins/kit/kit.zip")

    assert set(members(r)) == {
        ".claude-plugin/plugin.json",
        "skills/a/SKILL.md",
        "skills/a/references/x.md",
        "commands/db/migrate.md",
        "commands/go.md",
        "commands/lone.md",
        "agents/ops/check.md",
        "agents/solo.md",
    }


async def test_a_renamed_agent_ships_under_its_own_name(tmp_path):
    mcp = QuickMCP("t", config={})
    for name in ("alpha", "beta"):
        root = write(
            tmp_path / name,
            {
                ".claude-plugin/plugin.json": json.dumps({"name": name}),
                "agents/review.md": agent_md("review"),
            },
        )
        mcp.add_plugin(root)
    mcp.serve_bundles()

    assert mcp.plugins[1].agents == ("review@beta",)
    shipped = members(await fetch(mcp, "/plugins/t/beta.zip"))["agents/review.md"]
    assert shipped.decode() == agent_md("review")


@pytest.mark.parametrize(
    ("agents", "laid_out"),
    [
        (
            {"./x/solo.md": "one", "./y/solo.md": "two"},
            {"agents/solo.md": "one", "agents/solo-2.md": "two"},
        ),
        (
            {"./agents/solo.md": "one", "./y/solo.md": "two"},
            {"agents/solo.md": "one", "agents/solo-2.md": "two"},
        ),
        # The plugin's own files keep their paths, wherever the manifest lists them.
        (
            {
                "./x/solo.md": "one",
                "./y/solo.md": "two",
                "./agents/solo.md": "three",
                "./agents/solo-2.md": "four",
            },
            {
                "agents/solo.md": "three",
                "agents/solo-2.md": "four",
                "agents/solo-3.md": "one",
                "agents/solo-4.md": "two",
            },
        ),
    ],
    ids=["two-strangers", "own-first", "own-listed-last"],
)
async def test_agents_under_one_file_name_all_ship(tmp_path, agents, laid_out):
    manifest = json.dumps({"name": "kit", "agents": list(agents)})
    files = {".claude-plugin/plugin.json": manifest}
    files |= {path[2:]: agent_md(name) for path, name in agents.items()}
    mcp = kit_server(tmp_path, files)

    first = await fetch(mcp, "/plugins/kit/kit.zip")
    second = await fetch(mcp, "/plugins/kit/kit.zip")

    shipped = {p: b.decode() for p, b in members(first).items() if "agents/" in p}
    assert shipped == {path: agent_md(name) for path, name in laid_out.items()}
    assert first.content == second.content
    _, served, _ = await listed(mcp)
    assert served == sorted(f"kit_{name}" for name in agents.values())


async def test_nothing_unserved_is_shipped(tmp_path):
    files = {
        "skills/a/SKILL.md": skill("a"),
        "skills/a/.notes.md": "hidden\n",
        "skills/a/references/x.md": "# x\n",
        "rules/style.md": "---\ndescription: Style.\n---\nBe tidy.\n",
        "commands/db/migrate.md": "---\ndescription: Migrate.\n---\nGo.\n",
    }

    shipped = members(await fetch(kit_server(tmp_path, files), "/plugins/kit/kit.zip"))

    assert not [
        path
        for path in shipped
        if path.startswith("rules/")
        or path.endswith(("_index.md", "_index.json"))
        or "/." in path
    ]


async def test_the_text_is_what_mcp_serves(tmp_path):
    mcp = kit_server(tmp_path, LAID_OUT)
    mcp.add_rewriter(lambda site, text: text + "\nrewritten\n")

    shipped = members(await fetch(mcp, "/plugins/kit/kit.zip"))

    served = {
        "commands/go.md": "prompt://kit/go.prompt.md",
        "commands/lone.md": "prompt://kit/extra/lone.md",
        "agents/ops/check.md": "agent://kit/ops/check.md",
        "agents/solo.md": "agent://kit/more/solo.md",
        "skills/a/SKILL.md": "skill://kit/a/SKILL.md",
    }
    async with Client(mcp.server) as client:
        for path, uri in served.items():
            [content] = await client.read_resource(uri)
            assert shipped[path].decode() == content.text, path
    # A command with an argument is written in Claude Code's form (BND-11).
    assert shipped["commands/db/migrate.md"].decode() == (
        "---\ndescription: Migrate.\ndisable-model-invocation: true\n"
        'user-invocable: false\narguments: ["target"]\nargument-hint: "[target]"\n'
        "---\nMigrate $ARGUMENTS.\n\nrewritten\n"
    )
