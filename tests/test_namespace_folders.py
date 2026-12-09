"""Namespace folders (PLUG-79 to PLUG-81, RUL-19): every leading part of a namespace is
a folder of prompts, agents and rules, from its first segment down."""

from __future__ import annotations

import json

import pytest
from fastmcp import Client
from gateway_server import over_http
from mcp_types import INVALID_PARAMS
from plugin_server import agent_md, command_md, served, skill, write
from skill_server import read_directory, read_json, request

from kubed.mcp import QuickMCP
from kubed.mcp.plugins import PluginError, View, _labels, _ReadLabels
from kubed.mcp.protocol import MCPError

pytestmark = pytest.mark.unit

DIRECTORY = "inode/directory"
RULE = "---\ndescription: Style.\n---\nKeep it tidy.\n"


def manifest(name: str) -> str:
    return json.dumps({"name": name})


def plugin(tmp_path, name: str, files: dict[str, str]):
    """A plugin ``name`` holding ``files``, named by its manifest."""
    return write(
        tmp_path / name, {".claude-plugin/plugin.json": manifest(name), **files}
    )


def superpowers(tmp_path, config: dict | None = None) -> QuickMCP:
    """The design's probe: a skill under ``superpowers``, and the prompts, agents and
    rules of a plugin under ``superpowers/ultrapowers``."""
    tidy = plugin(tmp_path, "tidy", {"skills/tidy/SKILL.md": skill("tidy")})
    ultra = plugin(
        tmp_path,
        "ultrapowers",
        {
            "commands/spec-approved.md": command_md("Approve a spec."),
            "agents/review/reviewer.md": agent_md("reviewer", "Reviews."),
            "rules/style.md": RULE,
        },
    )
    return served(
        (tidy, "superpowers"), (ultra, "superpowers/ultrapowers"), config=config
    )


def folder(uri: str, name: str, kind: str, about: str) -> dict:
    return {
        "uri": uri,
        "mimeType": DIRECTORY,
        "name": name,
        "description": f"A folder of {kind} in {about}",
    }


async def rows_of(client, uri: str) -> list[dict]:
    return (await read_directory(client, uri=uri))["resources"]


async def read_text(client, uri: str) -> str:
    (content,) = await client.read_resource(uri)
    return content.text


@pytest.mark.parametrize(
    ("scheme", "kind"), [("prompt", "prompts"), ("agent", "agents"), ("rule", "rules")]
)
async def test_the_first_segment_is_a_folder(tmp_path, scheme, kind):
    async with Client(superpowers(tmp_path).server) as client:
        rows = await rows_of(client, f"{scheme}://superpowers")
        index = await read_json(client, f"{scheme}://superpowers/_index.json")
        index_md = await read_text(client, f"{scheme}://superpowers/_index.md")
    row = folder(
        f"{scheme}://superpowers/ultrapowers",
        "superpowers/ultrapowers",
        kind,
        "superpowers/ultrapowers",
    )
    assert rows == [row]
    assert index == [row]
    assert index_md == (
        f"{scheme}://superpowers/ultrapowers: "
        f"A folder of {kind} in superpowers/ultrapowers\n"
    )


async def test_a_leading_part_read_names_its_index(tmp_path):
    async with Client(superpowers(tmp_path).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource("prompt://superpowers")
    assert caught.value.error.code == INVALID_PARAMS
    assert caught.value.error.message == (
        "Resource not found: 'prompt://superpowers'. prompt://superpowers is a "
        "folder: read prompt://superpowers/_index.md to list it."
    )


async def test_the_namespace_and_its_files_are_unchanged(tmp_path):
    async with Client(superpowers(tmp_path).server) as client:
        prompts = await rows_of(client, "prompt://superpowers/ultrapowers")
        agents = await rows_of(client, "agent://superpowers/ultrapowers")
        review = await rows_of(client, "agent://superpowers/ultrapowers/review")
        rules = await rows_of(client, "rule://superpowers/ultrapowers")
    assert [(r["uri"], r["name"], r["mimeType"]) for r in prompts] == [
        (
            "prompt://superpowers/ultrapowers/spec-approved.md",
            "superpowers_spec-approved",
            "text/markdown",
        )
    ]
    assert agents == [
        folder(
            "agent://superpowers/ultrapowers/review",
            "superpowers/ultrapowers/review",
            "agents",
            "superpowers/ultrapowers",
        )
    ]
    assert [r["uri"] for r in review] == [
        "agent://superpowers/ultrapowers/review/reviewer.md"
    ]
    assert [(r["uri"], r["name"]) for r in rules] == [
        ("rule://superpowers/ultrapowers/style.md", "superpowers_style")
    ]


async def test_skill_keeps_its_own_rule(tmp_path):  # SKL-11
    async with Client(superpowers(tmp_path).server) as client:
        with pytest.raises(MCPError) as caught:
            await read_directory(client, uri="skill://superpowers")
        with pytest.raises(MCPError):
            await client.read_resource("skill://superpowers/_index.json")
    assert caught.value.error.message == "Directory not found"


async def test_a_three_segment_namespace_makes_two_leading_folders(tmp_path):
    root = plugin(tmp_path, "deep", {"commands/x.md": command_md("X.")})
    async with Client(served((root, "a/b/c")).server) as client:
        a = await rows_of(client, "prompt://a")
        b = await rows_of(client, "prompt://a/b")
        c = await rows_of(client, "prompt://a/b/c")
        b_md = await read_text(client, "prompt://a/b/_index.md")
    assert a == [folder("prompt://a/b", "a/b", "prompts", "a/b")]
    assert b == [folder("prompt://a/b/c", "a/b/c", "prompts", "a/b/c")]
    assert [r["uri"] for r in c] == ["prompt://a/b/c/x.md"]
    assert b_md == "prompt://a/b/c: A folder of prompts in a/b/c\n"


async def test_a_leading_part_merges_the_namespaces_below_it(tmp_path):
    one = plugin(tmp_path, "one", {"commands/x.md": command_md()})
    two = plugin(tmp_path, "two", {"agents/y.md": agent_md("y")})
    three = plugin(tmp_path, "three", {"commands/z.md": command_md()})
    mcp = served((one, "kit/one"), (two, "kit/two"), (three, "kit/three/deep"))
    async with Client(mcp.server) as client:
        prompts = await rows_of(client, "prompt://kit")
        agents = await rows_of(client, "agent://kit")
    assert prompts == [
        folder("prompt://kit/one", "kit/one", "prompts", "kit/one"),
        folder("prompt://kit/three", "kit/three", "prompts", "kit/three"),
    ]
    assert agents == [folder("agent://kit/two", "kit/two", "agents", "kit/two")]


async def test_a_view_admits_the_leading_parts_of_its_plugins_alone(tmp_path):
    one = plugin(tmp_path, "one", {"commands/x.md": command_md()})
    two = plugin(tmp_path, "two", {"commands/y.md": command_md()})
    lab = plugin(tmp_path, "lab", {"commands/z.md": command_md()})
    mcp = served((one, "kit/one"), (two, "kit/two"), (lab, "lab/deep"))
    mcp.plugin_view(lambda: View("one", lambda p: p.name == "one"))
    async with Client(mcp.server) as client:
        kit = await rows_of(client, "prompt://kit")
        with pytest.raises(MCPError) as caught:
            await rows_of(client, "prompt://lab")
        with pytest.raises(MCPError):
            await client.read_resource("prompt://lab/_index.md")
    assert [r["uri"] for r in kit] == ["prompt://kit/one"]
    assert caught.value.error.message == "Directory not found"


async def test_a_leading_part_with_no_file_below_is_no_folder(tmp_path):
    tidy = plugin(tmp_path, "tidy", {"skills/tidy/SKILL.md": skill("tidy")})
    tools = plugin(tmp_path, "tools", {"skills/t/SKILL.md": skill("t")})
    mcp = served((tidy, "superpowers"), (tools, "kit/tools"))
    async with Client(mcp.server) as client:
        for uri in ("prompt://superpowers", "prompt://kit", "agent://kit"):
            with pytest.raises(MCPError) as caught:
                await rows_of(client, uri)
            assert caught.value.error.message == "Directory not found"
        with pytest.raises(MCPError):
            await client.read_resource("rule://kit/_index.json")


@pytest.mark.parametrize("order", ["inside-first", "leading-first"])
async def test_a_folder_inside_a_namespace_keeps_its_namespaces_words(tmp_path, order):
    # kit/tools is a folder of plugin "top" (under kit) and a leading part of plugin
    # "deep" (under kit/tools/deep): it lies inside a namespace, so PLUG-68's words.
    top = plugin(tmp_path, "top", {"commands/tools/x.md": command_md()})
    deep = plugin(tmp_path, "deep", {"commands/y.md": command_md()})
    pairs = [(top, "kit"), (deep, "kit/tools/deep")]
    if order == "leading-first":
        pairs.reverse()
    async with Client(served(*pairs).server) as client:
        kit = await rows_of(client, "prompt://kit")
        tools = await rows_of(client, "prompt://kit/tools")
    assert kit == [folder("prompt://kit/tools", "kit/tools", "prompts", "kit")]
    assert tools == [
        folder(
            "prompt://kit/tools/deep", "kit/tools/deep", "prompts", "kit/tools/deep"
        ),
        {
            "uri": "prompt://kit/tools/x.md",
            "mimeType": "text/markdown",
            "name": "kit_tools_x",
            "description": "A command.",
            "_meta": tools[1]["_meta"],
        },
    ]


async def test_the_folders_are_never_listed(tmp_path):  # DLV-8
    config = {"delivery": {"listed": "skills,prompts,agents,rules"}}
    async with Client(superpowers(tmp_path, config).server) as client:
        listed = sorted(str(r.uri) for r in await client.list_resources())
    assert listed == [
        "agent://superpowers/ultrapowers/review/reviewer.md",
        "prompt://superpowers/ultrapowers/spec-approved.md",
        "rule://superpowers/ultrapowers/style.md",
        "skill://superpowers/tidy/SKILL.md",
    ]


async def test_a_leading_parts_index_site_is_its_first_plugins_namespace(tmp_path):
    one = plugin(tmp_path, "one", {"commands/db/x.md": command_md()})
    two = plugin(tmp_path, "two", {"commands/y.md": command_md()})
    mcp = served((one, "kit/one"), (two, "kit/two"))
    sites: dict[str, tuple[str, str]] = {}

    def record(site, text):
        if site.kind == "index":
            sites[site.uri] = (site.plugin.name, site.path)
        return text

    mcp.add_rewriter(record)
    async with Client(mcp.server) as client:
        await rows_of(client, "prompt://kit")
    assert sites["prompt://kit/_index.md"] == ("one", "commands")
    assert sites["prompt://kit/_index.json"] == ("one", "commands")
    assert sites["prompt://kit/one/db/_index.md"] == ("one", "commands/db")
    assert sites["prompt://kit/two/_index.md"] == ("two", "commands")
    build = (await mcp._plugins.pinned()).build
    assert _labels(build, "prompt://kit/_index.md") == _ReadLabels(
        "prompt://{library}/{path}/_index.md", "kit", "one"
    )


async def test_a_rewritten_leading_index_reads_as_rewritten(tmp_path):
    root = plugin(tmp_path, "deep", {"commands/x.md": command_md()})
    mcp = served((root, "kit/deep"))
    mcp.add_rewriter(
        lambda site, text: text + "<!-- kit -->\n" if site.uri.endswith(".md") else text
    )
    async with Client(mcp.server) as client:
        text = await read_text(client, "prompt://kit/_index.md")
    assert text == (
        "prompt://kit/deep: A folder of prompts in kit/deep\n<!-- kit -->\n"
    )


async def test_the_folders_read_behind_a_prefix(tmp_path):  # GW-5, GW-8
    async with over_http(superpowers(tmp_path), header="kb+") as client:
        index = await request(
            client, "resources/read", uri="kb+prompt://superpowers/_index.json"
        )
        rows = await read_directory(client, uri="kb+prompt://superpowers")
    (indexed,) = json.loads(index["contents"][0]["text"])
    assert indexed["uri"] == "kb+prompt://superpowers/ultrapowers"
    assert [r["uri"] for r in rows["resources"]] == ["prompt://superpowers/ultrapowers"]


# ---- a file and a folder never share an address (PLUG-80) --------------------------


def one_file(tmp_path, name: str, path: str, text: str | None = None):
    """A plugin ``name`` serving one file at ``path``."""
    if text is None:
        text = agent_md(None) if path.startswith("agents/") else command_md()
    return plugin(tmp_path, name, {path: text})


def refused(mcp: QuickMCP, root, namespace: str) -> str:
    with pytest.raises(PluginError) as caught:
        mcp.add_plugin(root, namespace=namespace)
    return str(caught.value)


def test_a_namespace_at_a_files_address_refuses_its_plugin(tmp_path):
    a = one_file(tmp_path, "a", "commands/x.md")
    b = one_file(tmp_path, "b", "commands/y.md")
    mcp = served((a, "kit"))
    assert refused(mcp, b, "kit/x.md") == (
        f"plugin {b} is not served: folder prompt://kit/x.md is a file of plugin a"
    )
    assert [p.name for p in mcp.plugins] == ["a"]


def test_a_file_at_a_namespaces_address_refuses_its_plugin(tmp_path):
    a = one_file(tmp_path, "a", "commands/x.md")
    b = one_file(tmp_path, "b", "commands/y.md")
    mcp = served((b, "kit/x.md"))
    assert refused(mcp, a, "kit") == (
        f"plugin {a} is not served: file prompt://kit/x.md is a folder of plugin b"
    )
    assert [p.name for p in mcp.plugins] == ["b"]


@pytest.mark.parametrize(
    ("scheme", "path", "inside"),
    [
        ("prompt", "commands/x.md", "commands/x.md/y.md"),
        ("agent", "agents/x.md", "agents/x.md/y.md"),
        ("rule", "rules/x.md", "rules/x.md/y.md"),
    ],
)
def test_a_folder_inside_a_namespace_at_a_files_address_refuses(
    tmp_path, scheme, path, inside
):
    text = RULE if scheme == "rule" else None
    a = one_file(tmp_path, "a", path, text)
    b = one_file(tmp_path, "b", inside, text)
    mcp = served((a, "kit"))
    assert refused(mcp, b, "kit") == (
        f"plugin {b} is not served: folder {scheme}://kit/x.md is a file of plugin a"
    )


def test_one_scheme_never_clashes_with_another(tmp_path):
    a = one_file(tmp_path, "a", "commands/x.md")
    b = one_file(tmp_path, "b", "agents/x.md/y.md")
    mcp = served((a, "kit"), (b, "kit"))
    assert [p.name for p in mcp.plugins] == ["a", "b"]


def test_a_plugin_colliding_with_itself_is_refused_naming_itself(tmp_path):
    root = write(
        tmp_path / "p",
        {
            ".claude-plugin/plugin.json": json.dumps(
                {"name": "p", "commands": ["./commands/", "./extra/x.md"]}
            ),
            "commands/extra/x.md/y.md": command_md(),
            "extra/x.md": command_md(),
        },
    )
    mcp = QuickMCP("t")
    assert refused(mcp, root, "kit") == (
        f"plugin {root} is not served: folder prompt://kit/extra/x.md is a file of "
        "plugin p"
    )


def test_the_set_is_checked_in_order_each_direction_in_turn(tmp_path):
    # d's file prompt://kit/x.md is b's folder (the second direction), and d's folder
    # prompt://kit/y.md is a's file (the first): b entered first, so b's is named.
    b = one_file(tmp_path, "b", "commands/z.md")
    a = one_file(tmp_path, "a", "commands/y.md")
    d = plugin(
        tmp_path,
        "d",
        {"commands/x.md": command_md(), "commands/y.md/w.md": command_md()},
    )
    mcp = served((b, "kit/x.md"), (a, "kit"))
    assert refused(mcp, d, "kit") == (
        f"plugin {d} is not served: file prompt://kit/x.md is a folder of plugin b"
    )
    mcp = served((a, "kit"), (b, "kit/x.md"))
    assert refused(mcp, d, "kit") == (
        f"plugin {d} is not served: folder prompt://kit/y.md is a file of plugin a"
    )


def test_a_staged_set_refuses_whatever_the_view_admits(tmp_path):
    a = one_file(tmp_path, "a", "commands/x.md")
    b = one_file(tmp_path, "b", "commands/y.md")
    mcp = served((a, "kit"))
    mcp.plugin_view(lambda: View("none", lambda p: False))
    staging = mcp.plugin_set()
    staging.keep(mcp.plugins[0])
    with pytest.raises(PluginError, match=r"folder prompt://kit/x\.md is a file"):
        staging.add(b, namespace="kit/x.md")
    assert [p.name for p in staging.plugins] == ["a"]


def test_an_agent_the_set_renames_makes_no_folder(tmp_path):
    # b's agents/x.md/w.md would make agent://kit/x.md, c's file; but a serves its name,
    # so b serves it renamed, at agent://kit/kit_x.md_w@b.md, and b is not refused.
    c = one_file(tmp_path, "c", "agents/x.md")
    a = one_file(tmp_path, "a", "agents/q.md", agent_md("x.md_w"))
    b = one_file(tmp_path, "b", "agents/x.md/w.md")
    mcp = served((c, "kit"), (a, "kit"), (b, "kit"))
    assert mcp.plugins[2].agents == ("kit_x.md_w@b",)
