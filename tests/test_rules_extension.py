"""``rules/list`` and ``rules/get``, the ``io.kubed/rules`` extension (RUL-15 to RUL-18)."""

from __future__ import annotations

from hashlib import sha256

import pytest
from fastmcp import Client
from gateway_server import over_http
from mcp_types import INVALID_PARAMS, METHOD_NOT_FOUND
from plugin_server import DEMO, served, write
from skill_server import read_bytes
from skill_server import request as send

from kubed.mcp import QuickMCP
from kubed.mcp.plugins import View
from kubed.mcp.protocol import MCPError
from kubed.mcp.rules import RulesExtension, entry, parse_rule

pytestmark = pytest.mark.unit

ENVELOPE = {"resultType": "complete", "ttlMs": 0, "cacheScope": "private"}

YAML = "---\nglobs: '**/*.yaml'\ndescription: YAML style.\n---\nTwo spaces.\n"
AGENTS = b"# Agents\n\nBe brief.\n"
URI = "rule://t/yaml-style.md"


async def request(client, method: str, **params) -> dict:
    """The result, less the ``_meta`` FastMCP adds to every one."""
    result = await send(client, method, **params)
    result.pop("_meta", None)
    return result


def plugin(tmp_path, files=None, name="p"):
    return write(
        tmp_path / name,
        files or {"rules/yaml-style.md": YAML, "rules/AGENTS.md": AGENTS.decode()},
    )


async def error_of(client, method, **params) -> MCPError:
    with pytest.raises(MCPError) as caught:
        await send(client, method, **params)
    return caught.value


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_the_rules_extension_is_declared(mode):  # DEMO ships one rule (a.md)
    async with Client(served((DEMO, None)).server, mode=mode) as client:
        extensions = client.session.server_capabilities.extensions or {}
    assert extensions["io.kubed/rules"] == {}


async def test_a_plugin_with_no_rules_lists_none(tmp_path):
    root = write(
        tmp_path / "p", {"commands/go.md": "---\ndescription: Go.\n---\nGo.\n"}
    )
    async with Client(served((root, None)).server) as client:
        assert await request(client, "rules/list") == {**ENVELOPE, "rules": []}


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_a_server_with_no_plugin_has_no_rules_extension(mode):
    async with Client(QuickMCP("t").server, mode=mode) as client:
        extensions = client.session.server_capabilities.extensions or {}
        listed = await error_of(client, "rules/list")
        got = await error_of(client, "rules/get", uri=URI)
    assert "io.kubed/rules" not in extensions
    assert listed.error.code == METHOD_NOT_FOUND
    assert got.error.code == METHOD_NOT_FOUND


async def test_rules_list_gives_each_entry_sorted_by_uri(tmp_path):
    data = YAML.encode()
    async with Client(served((plugin(tmp_path), None)).server) as client:
        listing = await request(client, "rules/list")
    assert listing["rules"] == [
        {
            "uri": "rule://t/AGENTS.md",
            "name": "AGENTS",
            "description": "Agents",
            "trigger": "always_on",
            "globs": [],
            "frontmatter": {},
            "digest": f"sha256:{sha256(AGENTS).hexdigest()}",
            "size": len(AGENTS),
        },
        {
            "uri": URI,
            "name": "yaml-style",
            "description": "YAML style.",
            "trigger": "glob",
            "globs": ["**/*.yaml"],
            "frontmatter": {"globs": "**/*.yaml", "description": "YAML style."},
            "digest": f"sha256:{sha256(data).hexdigest()}",
            "size": len(data),
        },
    ]
    assert {k: v for k, v in listing.items() if k != "rules"} == ENVELOPE


async def test_an_entry_has_no_description_when_the_rule_has_none(tmp_path):
    root = plugin(tmp_path, {"rules/bare.md": "Just text.\n"})
    async with Client(served((root, None)).server) as client:
        (found,) = (await request(client, "rules/list"))["rules"]
    assert "description" not in found
    assert list(found) == [
        "uri",
        "name",
        "trigger",
        "globs",
        "frontmatter",
        "digest",
        "size",
    ]


@pytest.mark.parametrize("served_as", ["plain", "crlf", "rewritten"])
async def test_the_digest_is_over_what_a_read_returns(tmp_path, served_as):
    root = tmp_path / "p"
    (root / "rules").mkdir(parents=True)
    body = (
        b"---\r\nglobs: '*.py'\r\n---\r\nTwo.\r\n" if served_as == "crlf" else b"Two.\n"
    )
    (root / "rules" / "c.md").write_bytes(body)
    mcp = served((root, None))
    if served_as == "rewritten":
        mcp.add_rewriter(lambda site, text: text.replace("Two", "Six"))
    async with Client(mcp.server) as client:
        (found,) = (await request(client, "rules/list"))["rules"]
        (content,) = await client.read_resource("rule://t/c.md")
    data = read_bytes(content)
    assert found["digest"] == f"sha256:{sha256(data).hexdigest()}"
    assert found["size"] == len(data)


async def test_a_cursor_is_refused(tmp_path):
    async with Client(served((plugin(tmp_path), None)).server) as client:
        refused = await error_of(client, "rules/list", cursor="1")
    assert (refused.error.code, refused.error.message) == (
        INVALID_PARAMS,
        "Invalid rules cursor",
    )


async def test_rules_get_gives_the_entry(tmp_path):
    async with Client(served((plugin(tmp_path), None)).server) as client:
        listing = await request(client, "rules/list")
        got = await request(client, "rules/get", uri=URI)
    (found,) = [e for e in listing["rules"] if e["uri"] == URI]
    assert got == {**ENVELOPE, "rule": found}


@pytest.mark.parametrize(
    "uri",
    [
        "rule://t/missing.md",
        "rule://t",
        "rule://t/_index.json",
        "skill://t/demo-guide/SKILL.md",
    ],
)
async def test_a_uri_that_is_no_rules_is_invalid_params(tmp_path, uri):
    async with Client(served((plugin(tmp_path), None)).server) as client:
        error = await error_of(client, "rules/get", uri=uri)
    assert (error.error.code, error.error.message, error.error.data) == (
        INVALID_PARAMS,
        f"Unknown rule URI: {uri}",
        {"uri": uri},
    )


@pytest.mark.parametrize("params", [{"uri": ""}, {}])
async def test_an_empty_uri_is_invalid_params(tmp_path, params):
    async with Client(served((plugin(tmp_path), None)).server) as client:
        error = await error_of(client, "rules/get", **params)
    assert error.error.code == INVALID_PARAMS


async def test_a_caller_cannot_change_what_the_next_caller_is_served():
    rule = parse_rule(YAML, "yaml-style")
    mcp = QuickMCP("t")
    mcp.server.add_extension(RulesExtension({URI: entry(rule, URI, YAML.encode())}))
    async with Client(mcp.server) as client:
        for method, params, key in (
            ("rules/list", {}, "rules"),
            ("rules/get", {"uri": URI}, "rule"),
        ):
            first = await request(client, method, **params)
            found = first[key][0] if key == "rules" else first[key]
            found["frontmatter"]["globs"] = "changed"
            found["globs"].append("x")
            again = await request(client, method, **params)
            found = again[key][0] if key == "rules" else again[key]
            assert found["frontmatter"]["globs"] == "**/*.yaml"
            assert found["globs"] == ["**/*.yaml"]


async def test_the_view_scopes_list_and_get(tmp_path):
    one = plugin(tmp_path, {"rules/a.md": "A.\n"}, "one")
    two = plugin(tmp_path, {"rules/b.md": "B.\n"}, "two")
    mcp = served((one, "one"), (two, "two"))
    mcp.plugin_view(lambda: View("one", lambda p: p.namespace == "one"))
    async with Client(mcp.server) as client:
        listing = await request(client, "rules/list")
        error = await error_of(client, "rules/get", uri="rule://two/b.md")
        (admitted,) = await client.read_resource("rule://one/a.md")
        with pytest.raises(Exception, match="not found"):
            await client.read_resource("rule://two/b.md")
    assert read_bytes(admitted) == b"A.\n"
    assert [e["uri"] for e in listing["rules"]] == ["rule://one/a.md"]
    assert error.error.message == "Unknown rule URI: rule://two/b.md"


async def test_an_entry_is_read_from_the_served_text(tmp_path):
    root = plugin(
        tmp_path, {"rules/a.md": "---\ndescription: Old.\nglobs: x\n---\nA.\n"}
    )
    mcp = served((root, None))
    mcp.add_rewriter(lambda site, text: text.replace("Old.", "New."))
    async with Client(mcp.server) as client:
        got = await request(client, "rules/get", uri="rule://t/a.md")
    assert got["rule"]["description"] == "New."
    assert got["rule"]["frontmatter"]["description"] == "New."


async def test_a_rule_a_rewrite_fails_is_neither_listed_nor_got(tmp_path):
    root = plugin(
        tmp_path,
        {
            "rules/a.md": "---\ntrigger: glob\nglobs: '*'\n---\nA.\n",
            "rules/b.md": "B.\n",
        },
    )
    mcp = served((root, None))
    mcp.add_rewriter(
        lambda site, text: text.replace("trigger: glob", "trigger: always_on")
    )
    async with Client(mcp.server) as client:
        listing = await request(client, "rules/list")
        error = await error_of(client, "rules/get", uri="rule://t/a.md")
    assert [e["uri"] for e in listing["rules"]] == ["rule://t/b.md"]
    assert error.error.code == INVALID_PARAMS


async def test_a_plugin_skipped_rule_is_not_listed(tmp_path):
    first = plugin(tmp_path, {"rules/a.md": "First.\n"}, "first")
    second = plugin(tmp_path, {"rules/a.md": "Second.\n"}, "second")
    mcp = served((first, "ns"), (second, "ns"))
    async with Client(mcp.server) as client:
        listing = await request(client, "rules/list")
    assert [e["uri"] for e in listing["rules"]] == ["rule://ns/a.md"]
    assert listing["rules"][0]["size"] == len(b"First.\n")


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_the_extension_is_declared_for_plugins_that_hold_no_rule(tmp_path, mode):
    root = write(
        tmp_path / "p", {"commands/go.md": "---\ndescription: Go.\n---\nGo.\n"}
    )
    async with Client(served((root, None)).server, mode=mode) as client:
        extensions = client.session.server_capabilities.extensions or {}
    assert extensions["io.kubed/rules"] == {}


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_a_rules_only_server_declares_the_extension(tmp_path, mode):
    root = write(tmp_path / "p", {"rules/a.md": "A.\n"})
    async with Client(served((root, None)).server, mode=mode) as client:
        extensions = client.session.server_capabilities.extensions or {}
    assert extensions["io.kubed/rules"] == {}


async def test_a_rules_only_plugin_gets_the_extension(tmp_path):
    root = write(tmp_path / "p", {"rules/a.md": "A.\n"})
    mcp = served((root, None))
    async with Client(mcp.server) as client:
        extensions = client.session.server_capabilities.extensions or {}
        listing = await request(client, "rules/list")
    assert extensions["io.kubed/rules"] == {}
    assert [e["uri"] for e in listing["rules"]] == ["rule://t/a.md"]


async def test_rules_list_and_get_answer_under_local(tmp_path):
    mcp = served((plugin(tmp_path), None))
    async with over_http(mcp, headers={"X-MCP-Via": "local"}) as client:
        listing = await request(client, "rules/list")
        got = await request(client, "rules/get", uri=URI)
    assert [e["uri"] for e in listing["rules"]] == ["rule://t/AGENTS.md", URI]
    assert got["rule"]["uri"] == URI


# -- behind a gateway (GW-4, GW-8, GW-12) ----------------------------------------------

LIB = {
    "rules/yaml.md": "---\ndescription: See skill://lib/guide/SKILL.md.\n---\nBody.\n"
}


async def test_rules_get_takes_the_prefix(tmp_path):
    mcp = QuickMCP("t", config={}, header_prefix=None)
    mcp.add_plugin(write(tmp_path / "lib", LIB), namespace="lib")
    async with over_http(mcp, header="kb+") as client:
        for sent in ("kb+rule://lib/yaml.md", "kb+rule://lib/x/../yaml.md"):
            got = (await request(client, "rules/get", uri=sent))["rule"]
            assert got["uri"] == "rule://lib/yaml.md"  # structured, never prefixed
            described = got["frontmatter"]["description"]
            assert described == "See skill://kb/lib/guide/SKILL.md."
        listed = (await request(client, "rules/list"))["rules"]
        assert [r["uri"] for r in listed] == ["rule://lib/yaml.md"]


async def test_a_prefixed_miss_names_the_uri_as_sent(tmp_path):
    mcp = QuickMCP("t", config={}, header_prefix=None)
    mcp.add_plugin(write(tmp_path / "lib", LIB), namespace="lib")
    sent = "kb+rule://lib/missing.md"
    async with over_http(mcp, header="kb+") as client:
        error = await error_of(client, "rules/get", uri=sent)
    assert error.code == INVALID_PARAMS
    assert error.message == f"Unknown rule URI: {sent}"
    assert error.data == {"uri": sent}


async def test_a_prefixed_list_prefixes_text_not_the_uri(tmp_path):
    files = {
        "rules/p.md": "---\nglobs: '**/*.py'\ndescription: See skill://lib/g/SKILL.md.\n---\nB.\n"
    }
    mcp = QuickMCP("t", config={}, header_prefix=None)
    mcp.add_plugin(write(tmp_path / "lib", files), namespace="lib")
    async with over_http(mcp, header="kb+") as client:
        (found,) = (await request(client, "rules/list"))["rules"]
    assert found["uri"] == "rule://lib/p.md"
    assert found["trigger"] == "glob"
    assert found["globs"] == ["**/*.py"]
    assert found["frontmatter"]["description"] == "See skill://kb/lib/g/SKILL.md."
    assert found["description"] == "See skill://kb/lib/g/SKILL.md."


async def test_non_ascii_rule_text_is_counted_in_bytes(tmp_path):
    text = "---\ndescription: Caf\u00e9 \u2014 \u65e5\u672c\u8a9e.\n---\nNa\u00efve \U0001f600.\n"
    mcp = served((plugin(tmp_path, {"rules/u.md": text}), None))
    async with Client(mcp.server) as client:
        (found,) = (await request(client, "rules/list"))["rules"]
        (content,) = await client.read_resource("rule://t/u.md")
    data = read_bytes(content)
    assert data == text.encode()
    assert found["size"] == len(text.encode()) > len(text)
    assert found["digest"] == f"sha256:{sha256(data).hexdigest()}"
    assert found["description"] == "Caf\u00e9 \u2014 \u65e5\u672c\u8a9e."
    assert found["frontmatter"]["description"] == found["description"]
