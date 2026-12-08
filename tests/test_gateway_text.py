"""The text a server serves behind a gateway: the prefix written into every plugin
address (GW-5 to GW-8, GW-10), inside the build its digests come from."""

from __future__ import annotations

import hashlib
import json
import logging

import pytest
from fastmcp import Client, Context
from fastmcp.utilities.tests import asgi_server
from gateway_server import KIT_TREE, kit, over_http
from plugin_server import write
from skill_server import BOTH, request

from kubed.mcp import QuickMCP
from kubed.mcp.gateway import SCHEMES, _write, prefixed
from kubed.mcp.protocol import MCPError

pytestmark = pytest.mark.unit

GUIDE = "skill://lib/guide/SKILL.md"
KB_GUIDE = "skill://kb/lib/guide/SKILL.md"
LIB = (*SCHEMES, "mail")


async def text_of(client, uri: str) -> str:
    return (await client.read_resource(uri))[0].text


async def test_a_prefixed_request_reads_prefixed_text(tmp_path):
    async with over_http(kit(tmp_path, config=BOTH), header="kb+") as client:
        skill = await text_of(client, GUIDE)
        assert "skill://kb/lib/guide/references/a.md" in skill
        assert "skill://kb/lib/guide/references/../SKILL.md" in skill
        assert "myskill://x" in skill
        assert "kb+kb+" not in skill
        a = await text_of(client, "skill://lib/guide/references/a.md")
        assert "Back to skill://kb/lib/guide/SKILL.md." in a
        index = await text_of(client, "skill://lib/guide/references/_index.md")
        assert index.strip()
        for line in index.splitlines():
            assert line.startswith("skill://kb/lib/guide/references/"), line
        rows = json.loads(await text_of(client, "skill://lib/guide/_index.json"))
        assert rows
        for row in rows:
            assert row["uri"].startswith("skill://kb/lib/guide"), row
        prompt = await client.get_prompt(
            "lib_ask", {"topic": "skill://lib/guide/references/a.md"}
        )
        said = prompt.messages[0].content.text
        assert "Ask about skill://kb/lib/guide/references/a.md" in said
        assert "kb+prompt://lib/ask.md" in said
        agent = await request(client, "agents/get", name="lib_scout")
        assert "kb+agent://lib/scout.md" in json.dumps(agent["instructions"])
        assert agent["_meta"]["io.kubed/agent"]["frontmatter"]["description"] == (
            "Scouts kb+agent://lib/scout.md."
        )
        listed = (await request(client, "skills/list"))["skills"]
        assert listed[0]["frontmatter"]["description"] == (
            "Start at skill://kb/lib/guide/SKILL.md."
        )


async def test_a_rules_text_and_its_index_are_prefixed(tmp_path):
    tree = {
        **KIT_TREE,
        "rules/yaml.md": (
            "---\ndescription: See skill://lib/guide/SKILL.md.\n---\n"
            "Read rule://lib/yaml.md.\n"
        ),
    }
    mcp = QuickMCP("t", config={})
    mcp.add_plugin(write(tmp_path / "kit", tree), namespace="lib")
    async with over_http(mcp, header="kb+") as client:
        text = await text_of(client, "rule://lib/yaml.md")
        assert "skill://kb/lib/guide/SKILL.md" in text
        assert "kb+rule://lib/yaml.md" in text
        assert "kb+kb+" not in text
        index = await text_of(client, "rule://lib/_index.json")
        assert "kb+rule://lib/yaml.md" in index
        rows = await request(client, "resources/directory/read", uri="kb+rule://lib")
        assert rows["resources"]
        for row in rows["resources"]:
            assert not row["uri"].startswith("kb+"), row


async def test_structured_fields_stay_plain(tmp_path):  # GW-8
    async with over_http(kit(tmp_path, config=BOTH), header="kb+") as client:
        resources = await client.list_resources()
        assert resources
        for resource in resources:
            assert "kb+" not in str(resource.uri) and "kb+" not in resource.name
        listed = await request(client, "skills/list")
        assert listed["skills"]
        for entry in listed["skills"]:
            assert "kb+" not in entry["uri"]
            for resource in entry["resources"]:
                assert "kb+" not in resource["uri"]
        children = await request(
            client, "resources/directory/read", uri="skill://lib/guide"
        )
        assert children["resources"]
        for child in children["resources"]:
            assert "kb+" not in child["uri"]
        agent = await request(client, "agents/get", name="lib_scout")
        assert agent["_meta"]["io.kubed/agent"]["skills"] == {"guide": GUIDE}


async def test_digests_agree_under_a_prefix(tmp_path):
    async with over_http(kit(tmp_path, config=BOTH), header="kb+") as client:
        entry = (await request(client, "skills/list"))["skills"][0]
        manifest = json.loads(await text_of(client, "skill://lib/guide/_manifest"))
        by_path = {f["path"]: f for f in manifest["files"]}
        assert by_path
        assert entry["resources"]
        for resource in entry["resources"]:
            data = (await text_of(client, resource["uri"])).encode()
            assert resource["size"] == len(data)
            assert resource["digest"] == f"sha256:{hashlib.sha256(data).hexdigest()}"
        for path, file in by_path.items():
            data = (await text_of(client, f"skill://lib/guide/{path}")).encode()
            assert file["size"] == len(data)
            assert file["hash"] == f"sha256:{hashlib.sha256(data).hexdigest()}"


@pytest.mark.parametrize("header", [None, "kb"])
async def test_with_no_prefix_the_build_is_the_objects_read(tmp_path, header):
    mcp = kit(tmp_path)

    @mcp.tool
    async def key() -> str:
        pin = await mcp._plugins.pinned()
        same = (
            pin.build.catalogue["lib/guide"]
            is (mcp._plugins.current[0].catalogue["lib/guide"])
        )
        return json.dumps([list(pin.key), same])

    async with over_http(mcp, header=header) as client:
        result = await client.call_tool("key", {})
    assert json.loads(result.data) == [[mcp.generation, None, None], True]


async def test_prefixed_and_plain_builds_stay_apart(tmp_path):  # GW-6
    mcp = kit(tmp_path)
    plain_reads = []
    for header in (None, "kb+", None):
        async with over_http(mcp, header=header) as client:
            text = await text_of(client, GUIDE)
        if header is None:
            plain_reads.append(text)
        else:
            assert "skill://kb/lib/guide/references" in text
    assert plain_reads[0] == plain_reads[1]
    assert "skill://kb/lib/guide/references" not in plain_reads[0]
    assert set(mcp._plugins._memo.builds) == {
        (mcp.generation, None, None),
        (mcp.generation, None, "kb+"),
    }


async def test_a_client_naming_prefixes_never_pushes_out_the_plain_build(
    tmp_path, monkeypatch
):  # GW-6, PLUG-55
    monkeypatch.setattr("kubed.mcp.plugins.BUILDS", 3)
    mcp = kit(tmp_path)
    plain = (mcp.generation, None, None)
    async with asgi_server(mcp.server) as running:
        async with Client(running.transport()) as client:
            await text_of(client, GUIDE)
        kept = mcp._plugins._memo.builds[plain]
        for n in range(8):
            transport = running.transport(headers={"X-MCP-Resource-Prefix": f"p{n}+"})
            async with Client(transport) as client:
                assert f"skill://p{n}/lib/guide" in await text_of(client, GUIDE)
            builds = mcp._plugins._memo.builds
            assert len(builds) <= 3
            assert builds.get(plain) is kept
    assert (mcp.generation, None, "p7+") in builds


async def test_the_writer_is_named_in_a_failure_log(tmp_path, caplog):  # PLUG-59
    mcp = kit(tmp_path)

    def rename(site, text):
        return text.replace("name: guide", "name: other")

    mcp.add_rewriter(rename)
    async with over_http(mcp, header="kb+") as client:
        with pytest.raises(MCPError):
            await text_of(client, GUIDE)
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("rename, gateway prefix (GW-5) failed" in m for m in errors), errors


async def test_the_writer_runs_after_the_servers_rewriters(tmp_path):
    mcp = kit(tmp_path)
    shown = []

    def append(site, text):
        shown.append(text)
        if site.path.endswith("SKILL.md"):
            return text + "Also skill://lib/guide/references/a.md.\n"
        return text

    mcp.add_rewriter(append)
    async with over_http(mcp, header="kb+") as client:
        text = await text_of(client, GUIDE)
    assert text.endswith("Also skill://kb/lib/guide/references/a.md.\n")
    assert shown
    assert not any("skill://kb/lib/guide/references" in t for t in shown)


async def test_a_prefixed_argument_is_not_prefixed_again(tmp_path):  # Review Focus 4
    async with over_http(kit(tmp_path), header="kb+") as client:
        prompt = await client.get_prompt("lib_ask", {"topic": KB_GUIDE})
    said = prompt.messages[0].content.text
    assert "Ask about " + KB_GUIDE in said
    assert "kb+kb+" not in said


async def test_a_tool_reading_inside_a_prefixed_request_gets_the_prefixed_text(
    tmp_path,
):
    mcp = kit(tmp_path)

    @mcp.tool
    async def read(ctx: Context) -> str:
        return (await ctx.read_resource(GUIDE)).contents[0].content

    async with over_http(mcp, header="kb+") as client:
        result = await client.call_tool("read", {})
    assert "skill://kb/lib/guide/references/a.md" in result.data


async def test_the_servers_own_material_is_not_rewritten(tmp_path):  # GW-10
    mcp = kit(tmp_path)
    said = "see skill://lib/guide/SKILL.md"

    @mcp.prompt
    def own() -> str:
        return said

    @mcp.resource("own://note")
    def note() -> str:
        return said

    @mcp.tool
    def tool() -> str:
        return said

    async with over_http(mcp, header="kb+") as client:
        prompt = await client.get_prompt("own", {})
        assert prompt.messages[0].content.text == said
        assert await text_of(client, "own://note") == said
        assert (await client.call_tool("tool", {})).data == said


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("skill://x/y.md", "skill://kb/x/y.md"),
        ("prompt://x agent://y rule://z", "kb+prompt://x kb+agent://y kb+rule://z"),
        ("skill://kb/x/y.md", "skill://kb/x/y.md"),
        (
            "kb+prompt://x kb+agent://y kb+rule://z",
            "kb+prompt://x kb+agent://y kb+rule://z",
        ),
        ("kb+skill://x/y.md", "skill://kb/x/y.md"),
        ("(kb+skill://x) /skill://x", "(skill://kb/x) /skill://kb/x"),
        (
            "n8n+skill://x myskill://x my-skill://x",
            "n8n+skill://x myskill://x my-skill://x",
        ),
        ("n8n+prompt://x", "n8n+prompt://x"),
        ("skill://kbx/y skill://kb", "skill://kb/kbx/y skill://kb/kb"),
    ],
)
def test_the_gateways_form_of_a_skill_address(text, expected):  # GW-13
    assert prefixed(text, "kb+") == expected
    assert prefixed(expected, "kb+") == expected  # idempotent


def test_the_target_is_the_prefix_less_its_plus():
    assert prefixed("skill://x", "a.b-c+") == "skill://a.b-c/x"
    assert prefixed("prompt://x", "a.b-c+") == "a.b-c+prompt://x"


def test_without_a_prefix_a_kb_skill_address_stays_plain():
    for text in ("skill://kb/x", "kb+skill://x", "skill://x"):
        assert prefixed(text, None) is text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("mail://inbox/a", "kb+mail://inbox/a"),
        (
            "mail://inbox/a skill://x prompt://y",
            "kb+mail://inbox/a skill://kb/x kb+prompt://y",
        ),
        ("mail://kb/inbox", "kb+mail://kb/inbox"),  # the segment form is skill's alone
        (
            "xmail://a my-mail://a n8n+mail://a kb+mail://a",
            "xmail://a my-mail://a n8n+mail://a kb+mail://a",
        ),
        ('(mail://a) "mail://b"', '(kb+mail://a) "kb+mail://b"'),
    ],
)
def test_a_library_scheme_takes_the_plus_form(text, expected):  # GW-13
    assert _write(text, "kb+", LIB) == expected
    assert _write(expected, "kb+", LIB) == expected


def test_only_the_schemes_given_are_written():
    # a library-only list leaves a plugin's skill:// alone, an empty one writes nothing
    got = _write("skill://x kb+skill://y mail://a", "kb+", ("mail",))
    assert got == "skill://x kb+skill://y kb+mail://a"
    assert _write("a ://x skill://y", "kb+", ()) == "a ://x skill://y"


def test_without_the_library_its_scheme_is_text():
    assert _write("mail://a", "kb+", SCHEMES) == "mail://a"
    text = "mail://a"
    assert _write(text, None, LIB) is text
