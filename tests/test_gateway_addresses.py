"""The addresses a client sends behind a gateway: the prefix taken off before any
provider is asked, and a miss naming the address as sent (GW-4, SKL-14, SKL-16, SKL-18).

Reads go out raw, by ``request``: FastMCP's ``Client.read_resource`` normalises a URI
before sending it, which would hide the dot segments the server is meant to resolve.
"""

from __future__ import annotations

import json
import logging
import re

import pytest
from fastmcp import Context
from fastmcp.exceptions import NotFoundError
from gateway_server import KIT_TREE, kit, over_http
from plugin_server import write
from skill_server import DIRECTORY, request

from kubed.mcp import QuickMCP
from kubed.mcp.gateway import (
    SCHEMES,
    _as_sent,
    _plain,
    _take,
    _TakeThePrefix,
    prefixed,
    unprefixed,
)
from kubed.mcp.protocol import MCPError, Middleware

pytestmark = pytest.mark.unit

LIB = (*SCHEMES, "mail")


@pytest.mark.parametrize(
    ("uri", "prefix", "expected"),
    [
        ("kb+skill://lib/guide/SKILL.md", "kb+", "skill://lib/guide/SKILL.md"),
        ("kb+prompt://lib/ask.md", "kb+", "prompt://lib/ask.md"),
        ("kb+agent://lib/scout.md", "kb+", "agent://lib/scout.md"),
        ("kb+rule://lib/yaml.md", "kb+", "rule://lib/yaml.md"),
        ("xx+skill://lib/guide/SKILL.md", "kb+", "xx+skill://lib/guide/SKILL.md"),
        ("kb+skill://lib/guide/SKILL.md", None, "kb+skill://lib/guide/SKILL.md"),
        (
            "kb+skill://lib/guide/references/../SKILL.md",
            "kb+",
            "skill://lib/guide/SKILL.md",
        ),
        ("skill://lib/guide/references/..", None, "skill://lib/guide"),
        (
            "skill://lib/guide/references/../SKILL.md",
            None,
            "skill://lib/guide/SKILL.md",
        ),
        ("skill://lib/../..", None, "skill://%2F"),
        ("skill://lib/guide/references%2Fa.md", None, "skill://%2F"),
        ("kb+skill://lib/guide%2fSKILL.md", "kb+", "skill://%2F"),
        (
            "kb+skill://lib/guide/./SKILL.md#top",
            "kb+",
            "skill://lib/guide/SKILL.md#top",
        ),
        (
            "kb+skill://lib/guide/SKILL.md?v=../x",
            "kb+",
            "skill://lib/guide/SKILL.md?v=../x",
        ),
        ("workspace://a%2Fb/../c", "kb+", "workspace://a%2Fb/../c"),
        # GW-14: an escaped / counts in the path alone.
        (
            "kb+prompt://lib/ask.md?arguments=%7B%22p%22%3A%22a%2Fb%22%7D",
            "kb+",
            "prompt://lib/ask.md?arguments=%7B%22p%22%3A%22a%2Fb%22%7D",
        ),
        ("skill://lib/guide/SKILL.md#a%2fb", None, "skill://lib/guide/SKILL.md#a%2fb"),
        ("kb+prompt://lib/a%2Fb.md?x=%2F", "kb+", "prompt://%2F"),
        ("skill://kb/lib%2Fguide/SKILL.md?x=1", "kb+", "skill://%2F"),
        ("skill://lib/guide%2F?x#y", None, "skill://%2F"),
        ("kb+kb+skill://lib/guide/SKILL.md", "kb+", "kb+kb+skill://lib/guide/SKILL.md"),
        # Not in the brief: a trailing slash names no folder, so it stays a plain miss
        # (test_skill_folders.py::test_a_trailing_slash_is_a_plain_miss).
        ("skill://lib/guide/references/", None, "skill://lib/guide/references/"),
        ("kb+skill://lib/guide/./", "kb+", "skill://lib/guide/"),
        ("skill://lib//guide/SKILL.md", None, "skill://lib/guide/SKILL.md"),
    ],
)
def test_the_plain_address(uri, prefix, expected):  # Review Focus 3: the #/? rows
    assert _plain(uri, prefix) == expected


READS_BACK = [  # (method, sent under "kb+", the plain address read for comparison)
    ("resources/read", "kb+skill://lib/guide/SKILL.md", "skill://lib/guide/SKILL.md"),
    (
        "resources/read",
        "kb+skill://lib/guide/references/a.md",
        "skill://lib/guide/references/a.md",
    ),
    (
        "resources/read",
        "kb+skill://lib/guide/references/../SKILL.md",
        "skill://lib/guide/SKILL.md",
    ),
    ("resources/read", "kb+skill://lib/guide/_index.md", "skill://lib/guide/_index.md"),
    ("resources/read", "kb+skill://lib/guide/_manifest", "skill://lib/guide/_manifest"),
    ("skills/get", "kb+skill://lib/guide/SKILL.md", "skill://lib/guide/SKILL.md"),
    ("resources/directory/read", "kb+skill://lib/guide", "skill://lib/guide"),
    ("resources/read", "skill://kb/lib/guide/SKILL.md", "skill://lib/guide/SKILL.md"),
    ("skills/get", "skill://kb/lib/guide/SKILL.md", "skill://lib/guide/SKILL.md"),
    ("resources/directory/read", "skill://kb/lib/guide", "skill://lib/guide"),
    (
        "resources/read",
        "skill://kb/lib/guide/references/../SKILL.md",
        "skill://lib/guide/SKILL.md",
    ),
    (
        "skills/get",
        "kb+skill://lib/guide/references/../SKILL.md",
        "skill://lib/guide/SKILL.md",
    ),
    (
        "resources/directory/read",
        "kb+skill://lib/guide/references/..",
        "skill://lib/guide",
    ),
]


@pytest.mark.parametrize(("method", "sent", "plain"), READS_BACK)
async def test_every_link_reads_back_under_the_prefix(tmp_path, method, sent, plain):
    async with over_http(kit(tmp_path), header="kb+") as client:
        got = await request(client, method, uri=sent)
        want = await request(client, method, uri=plain)
    if method == "resources/read":
        assert got["contents"]
        assert [c["uri"] for c in got["contents"]] == [sent] * len(got["contents"])
        assert [c["uri"] for c in want["contents"]] == [plain] * len(want["contents"])
        got = {**got, "contents": [{**c, "uri": plain} for c in got["contents"]]}
    assert got == want


class _Seen(Middleware):
    """Records the message each read and extension method arrives with."""

    def __init__(self) -> None:
        self.messages: list = []

    async def on_read_resource(self, context, call_next):
        self.messages.append(context.message)
        return await call_next(context)

    async def on_request(self, context, call_next):
        if context.method in ("skills/get", "resources/directory/read"):
            self.messages.append(context.message)
        return await call_next(context)


SEEN = [  # (header, method, sent, what the providers are asked)
    (
        "kb+",
        "skills/get",
        "kb+skill://lib/guide/SKILL.md",
        "skill://lib/guide/SKILL.md",
    ),
    ("kb+", "resources/directory/read", "kb+skill://lib/guide", "skill://lib/guide"),
    (
        "kb+",
        "resources/read",
        "kb+skill://lib/guide/SKILL.md",
        "skill://lib/guide/SKILL.md",
    ),
    (None, "skills/get", "skill://lib/guide/SKILL.md", "skill://lib/guide/SKILL.md"),
    (None, "resources/directory/read", "skill://lib/guide", "skill://lib/guide"),
    (
        None,
        "resources/read",
        "skill://lib/guide/SKILL.md",
        "skill://lib/guide/SKILL.md",
    ),
    (
        "kb+",
        "skills/get",
        "kb+skill://lib/guide/references/../SKILL.md",
        "skill://lib/guide/SKILL.md",
    ),
    (
        "kb+",
        "resources/directory/read",
        "kb+skill://lib/guide/./references",
        "skill://lib/guide/references",
    ),
    (
        None,
        "skills/get",
        "skill://lib/guide/./SKILL.md",
        "skill://lib/guide/SKILL.md",
    ),
    (
        None,
        "resources/directory/read",
        "skill://lib/guide/references/..",
        "skill://lib/guide",
    ),
]


@pytest.mark.parametrize(("header", "method", "sent", "asked"), SEEN)
async def test_the_providers_are_asked_the_plain_address(
    tmp_path, header, method, sent, asked
):
    """FastMCP hands an extension method's raw params to ``on_request`` as a dict and
    a read's as a model; either way, inside the strip only the plain address is seen,
    and with nothing to take off the message is the very one that arrived. A read's
    address is taken at the seam, before FastMCP looks it up (APP-19), so its whole
    chain sees the plain one and the component strip finds nothing to take."""
    mcp = kit(tmp_path)
    outside, inside = _Seen(), _Seen()
    taker = next(
        i for i, m in enumerate(mcp.server.middleware) if isinstance(m, _TakeThePrefix)
    )
    mcp.server.middleware.insert(taker, outside)
    mcp.server.add_middleware(inside)
    async with over_http(mcp, header=header) as client:
        await request(client, method, uri=sent)
    (before,), (after,) = outside.messages, inside.messages
    if method == "resources/read":
        assert (str(before.uri), str(after.uri)) == (asked, asked)
        assert after is before
    else:
        assert type(before) is dict and type(after) is dict
        assert (before["uri"], after["uri"]) == (sent, asked)
        assert (after is before) == (sent == asked)


RULE_TREE = {
    **KIT_TREE,
    "rules/yaml.md": (
        "---\ndescription: See skill://lib/guide/SKILL.md.\n---\n"
        "Read rule://lib/yaml.md.\n"
    ),
}


def _with_a_rule(tmp_path):
    mcp = QuickMCP("t", config={})
    mcp.add_plugin(write(tmp_path / "kit", RULE_TREE), namespace="lib")
    return mcp


# An address in served text: up to whitespace or a closing bracket or quote, less the
# punctuation that ends a sentence.
_KB_ADDRESS = re.compile(r"skill://kb/[^\s\"'<>()\[\]`]+")


def _addresses(text: str) -> set[str]:
    return {found.rstrip(".,;:") for found in _KB_ADDRESS.findall(text)}


async def test_a_prefixed_rule_reads(tmp_path):  # Review Focus 5
    async with over_http(_with_a_rule(tmp_path), header="kb+") as client:
        plain = await request(client, "resources/read", uri="rule://lib/yaml.md")
        for sent in ("kb+rule://lib/yaml.md", "kb+rule://lib/x/../yaml.md"):
            got = await request(client, "resources/read", uri=sent)
            assert got["contents"][0]["text"] == plain["contents"][0]["text"], sent
            assert got["contents"][0]["uri"] == sent
        with pytest.raises(MCPError):
            await request(client, "resources/read", uri="kb+rule://lib/%2Fyaml.md")


async def test_every_address_in_the_served_text_reads(tmp_path):
    async with over_http(kit(tmp_path), header="kb+") as client:

        async def text_of(uri: str) -> str:
            result = await request(client, "resources/read", uri=uri)
            return result["contents"][0]["text"]

        index_json = await text_of("skill://lib/guide/_index.json")
        folders = {
            row["uri"] for row in json.loads(index_json) if row["mimeType"] == DIRECTORY
        }
        found: set[str] = set()
        for uri in (
            "skill://lib/guide/SKILL.md",
            "skill://lib/guide/references/a.md",
            "skill://lib/guide/_index.md",
        ):
            found |= _addresses(await text_of(uri))
        found |= _addresses(index_json)
        assert "skill://kb/lib/guide/references/a.md" in found
        assert "skill://kb/lib/guide/references/../SKILL.md" in found
        assert folders and folders <= found
        for address in sorted(found):
            # A folder serves no content (SKL-18): it is read by its listing.
            if address in folders:
                listed = await request(client, "resources/directory/read", uri=address)
                assert listed["resources"], address
            else:
                read = await request(client, "resources/read", uri=address)
                assert read["contents"], address


MISSES = [  # (method, header, sent)
    ("resources/read", "kb+", "xx+skill://lib/guide/SKILL.md"),
    ("resources/read", None, "kb+skill://lib/guide/SKILL.md"),
    ("skills/get", "kb+", "xx+skill://lib/guide/SKILL.md"),
    ("skills/get", None, "kb+skill://lib/guide/SKILL.md"),
    ("resources/directory/read", None, "kb+skill://lib/guide"),
    ("resources/read", None, "skill://lib/../.."),
    *[
        (m, h, u)
        for h in (None, "kb+")
        for (m, u) in [
            ("resources/read", f"{h or ''}skill://lib/guide/references%2Fa.md"),
            ("resources/read", f"{h or ''}skill://lib/guide/references%2fa.md"),
            ("skills/get", f"{h or ''}skill://lib%2Fguide/SKILL.md"),
            ("resources/directory/read", f"{h or ''}skill://lib/guide%2Freferences"),
            ("skills/get", f"{h or ''}skill://lib/../.."),
            ("resources/read", f"{'skill://kb/' if h else 'skill://'}lib/guide%2fa.md"),
            ("resources/directory/read", f"{h or ''}skill://lib/../.."),
            # Review Focus 2: a trailing slash misses as undotted, naming the sent one.
            (
                "resources/directory/read",
                f"{h or ''}skill://lib/guide/references/../",
            ),
            # Review Focus 3: resolves to a file other than SKILL.md.
            ("skills/get", f"{h or ''}skill://lib/guide/SKILL.md/../references/a.md"),
        ]
    ],
]


def _named(error, missing: str, sent: str) -> tuple:
    """An error's code, message and data, with ``missing`` named ``sent`` instead."""
    data = error.data
    if isinstance(data, dict):
        data = {k: sent if v == missing else v for k, v in data.items()}
    return error.code, error.message.replace(missing, sent), data


@pytest.mark.parametrize(("method", "header", "sent"), MISSES)
async def test_what_resolves_to_nothing_fails_as_a_missing_one_does(
    tmp_path, method, header, sent
):
    missing = (
        "skill://lib/nope"
        if method == "resources/directory/read"
        else "skill://lib/nope/SKILL.md"
    )
    async with over_http(kit(tmp_path), header=header) as client:
        with pytest.raises(MCPError) as caught:
            await request(client, method, uri=sent)
        with pytest.raises(MCPError) as nope:
            await request(client, method, uri=missing)
    assert missing in nope.value.error.message or method == "resources/directory/read"
    got = caught.value.error
    assert (got.code, got.message, got.data) == _named(nope.value.error, missing, sent)


# The kit's references folder as its index reads under kb+ (GW-10).
REFERENCES_INDEX = "skill://kb/lib/guide/references/a.md: A\n"


async def test_a_folder_reads_as_its_index_as_sent(tmp_path):
    sent = "kb+skill://lib/guide/references"
    async with over_http(kit(tmp_path), header="kb+") as client:
        folder = await request(client, "resources/read", uri=sent)
        index = await request(client, "resources/read", uri=f"{sent}/_index.md")
    (content,) = folder["contents"]
    assert content["uri"] == sent
    assert content["mimeType"] == "text/markdown"
    assert content["text"] == index["contents"][0]["text"] == REFERENCES_INDEX


async def test_a_tool_reading_inside_a_prefixed_request_is_told_the_address_it_sent(
    tmp_path,
):
    """A server-side read misses with FastMCP's ``NotFoundError``, naming the address
    the tool passed, not the stripped one; a folder reads as its index, prefixed."""
    mcp = kit(tmp_path)

    @mcp.tool
    async def read(uri: str, ctx: Context) -> str:
        try:
            result = await ctx.read_resource(uri)
        except NotFoundError as missing:
            return f"missing: {missing}"
        return f"read: {result.contents[0].content}"

    missing = "kb+skill://lib/nope/SKILL.md"
    folder = "kb+skill://lib/guide/references"
    async with over_http(mcp, header="kb+") as client:
        miss = (await client.call_tool("read", {"uri": missing})).data
        text = (await client.call_tool("read", {"uri": folder})).data
        index = await request(client, "resources/read", uri=f"{folder}/_index.md")
    assert miss == f"missing: Unknown resource: {missing!r}"
    assert index["contents"][0]["text"] == REFERENCES_INDEX
    assert text == f"read: {REFERENCES_INDEX}"


def test_any_other_error_names_the_address_as_sent():
    passed, sent = "skill://lib/nope/SKILL.md", "kb+skill://lib/nope/SKILL.md"
    renamed = _as_sent(
        MCPError(code=-32602, message=f"x {passed}", data={"uri": passed, "x": 1}),
        passed,
        sent,
    )
    assert isinstance(renamed, MCPError)
    assert (renamed.code, renamed.message, renamed.data) == (
        -32602,
        f"x {sent}",
        {"uri": sent, "x": 1},
    )
    assert _as_sent(ValueError(passed), passed, sent) is None


@pytest.mark.parametrize(
    ("uri", "prefix", "expected"),
    [
        ("kb+skill://lib/guide/SKILL.md", "kb+", "skill://lib/guide/SKILL.md"),
        ("kb+prompt://lib/ask.md", "kb+", "prompt://lib/ask.md"),
        ("kb+agent://lib/scout.md", "kb+", "agent://lib/scout.md"),
        ("kb+rule://lib/yaml.md", "kb+", "rule://lib/yaml.md"),
        ("a.b-c+skill://x", "a.b-c+", "skill://x"),
        ("xx+skill://lib/guide/SKILL.md", "kb+", "xx+skill://lib/guide/SKILL.md"),
        ("kb+skill://lib/guide/SKILL.md", None, "kb+skill://lib/guide/SKILL.md"),
        ("skill://lib/guide/SKILL.md", "kb+", "skill://lib/guide/SKILL.md"),
        ("skill://kb/lib/guide/SKILL.md", "kb+", "skill://lib/guide/SKILL.md"),
        ("skill://kb/lib/guide/SKILL.md", None, "skill://kb/lib/guide/SKILL.md"),
        ("skill://n8n/lib/SKILL.md", "kb+", "skill://n8n/lib/SKILL.md"),
        ("skill://kb/a/../b%2Fc", "kb+", "skill://a/../b%2Fc"),
        ("kb+kb+skill://lib/guide/SKILL.md", "kb+", "kb+kb+skill://lib/guide/SKILL.md"),
        ("KB+skill://lib/guide/SKILL.md", "kb+", "KB+skill://lib/guide/SKILL.md"),
        ("kb+workspace://a", "kb+", "kb+workspace://a"),
        ("kb+skill://lib/a/../b%2Fc", "kb+", "skill://lib/a/../b%2Fc"),
        ("", "kb+", ""),
    ],
)
def test_unprefixed(uri, prefix, expected):
    assert unprefixed(uri, prefix) == expected


def test_unprefixed_defaults_to_no_prefix():
    assert unprefixed("kb+skill://x") == "kb+skill://x"


@pytest.mark.parametrize("bad", ["", "kb", "1b+", "k" * 64 + "+", "kb +"])
def test_unprefixed_refuses_an_invalid_prefix(bad):
    with pytest.raises(ValueError) as refused:
        unprefixed("skill://x", bad)
    with pytest.raises(ValueError) as by_prefixed:
        prefixed("skill://x", bad)
    assert str(refused.value) == str(by_prefixed.value)


@pytest.mark.parametrize(
    "address",
    ["skill://lib/guide/SKILL.md", "prompt://lib/ask.md", "agent://lib/scout.md"],
)
@pytest.mark.parametrize("prefix", ["kb+", "a.b-c+"])
def test_unprefixed_inverts_prefixed(address, prefix):
    assert unprefixed(prefixed(address, prefix), prefix) == address


@pytest.mark.parametrize(
    ("uri", "prefix", "expected"),
    [
        ("kb+mail://inbox/a", "kb+", "mail://inbox/a"),
        ("kb+mail://inbox/../inbox/./a", "kb+", "mail://inbox/a"),
        ("mail://alice/files/a%2Fb", None, "mail://%2F"),
        ("kb+mail://inbox/", "kb+", "mail://inbox/"),
        ("mail://kb/inbox/a", "kb+", "mail://kb/inbox/a"),
        ("n8n+mail://inbox/a", "kb+", "n8n+mail://inbox/a"),
        ("kb+mail://inbox/a", None, "kb+mail://inbox/a"),
        ("kb+mail://inbox/a?x=../y#z", "kb+", "mail://inbox/a?x=../y#z"),
    ],
)
def test_the_plain_address_of_a_library_scheme(uri, prefix, expected):
    assert _plain(uri, prefix, LIB) == expected


def test_the_default_schemes_are_the_plugins():
    assert _plain("kb+mail://inbox/a", "kb+") == "kb+mail://inbox/a"


def test_taking_a_library_prefix_off_one_address():
    assert _take("kb+mail://inbox/a", "kb+", LIB) == "mail://inbox/a"
    assert _take("mail://kb/inbox", "kb+", LIB) == "mail://kb/inbox"
    assert _take("kb+mail://x", None, LIB) == "kb+mail://x"
    with pytest.raises(ValueError):
        _take("kb+mail://x", "kb", LIB)


async def test_a_skill_address_reads_with_its_scheme_in_any_case(tmp_path):
    async with over_http(kit(tmp_path)) as client:
        got = await request(client, "resources/read", uri="SKILL://lib/guide/SKILL.md")
    assert got["contents"][0]["text"].startswith("---\nname: guide")
    assert got["contents"][0]["uri"] == "SKILL://lib/guide/SKILL.md"


@pytest.mark.parametrize("scheme", ["s\u212aill", "\u017fkill"])  # Kelvin sign, long s
async def test_a_scheme_folds_in_ascii_alone(tmp_path, scheme):
    sent = f"{scheme}://lib/guide/SKILL.md"
    async with over_http(kit(tmp_path)) as client:
        with pytest.raises(MCPError) as caught:
            await request(client, "resources/read", uri=sent)
    assert repr(sent) in str(caught.value)  # a miss, named as sent


# ---- GW-16: a target named like a plugin namespace is warned of ---------------------

WARNED = (
    "gateway target 'kb' is also a plugin namespace: its skill://kb/ addresses cannot be "
    "told from the gateway's form, so serve this server under another target"
)


def _warned(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "kubed.mcp.plugins" and r.levelno == logging.WARNING
    ]


@pytest.mark.parametrize("namespace", ["kb", "kb/inner"])
async def test_a_target_named_like_a_namespace_is_warned_of_once(
    tmp_path, caplog, namespace
):
    mcp = QuickMCP("t", config={})
    mcp.add_plugin(write(tmp_path / "kit", KIT_TREE), namespace=namespace)
    caplog.set_level(logging.WARNING, logger="kubed.mcp.plugins")
    for n in range(2):  # two connections, one warning
        if n:  # a new plugin forces a second build for the target
            mcp.add_plugin(write(tmp_path / "kit2", KIT_TREE), namespace="other")
        async with over_http(mcp, header="kb+") as client:
            agent = await client.read_resource(f"kb+agent://{namespace}/scout.md")
            assert "scout" in agent[0].text  # other schemes still read
    assert _warned(caplog) == [WARNED]


@pytest.mark.parametrize(
    "namespace, header", [("lib", "kb+"), ("kbx", "kb+"), ("kb", "kbx+"), ("kb", None)]
)
async def test_no_warning_when_no_namespace_is_the_target(
    tmp_path, caplog, namespace, header
):
    mcp = QuickMCP("t", config={})
    mcp.add_plugin(write(tmp_path / "kit", KIT_TREE), namespace=namespace)
    caplog.set_level(logging.WARNING, logger="kubed.mcp.plugins")
    async with over_http(mcp, header=header) as client:
        agent = await client.read_resource(
            f"{header or ''}agent://{namespace}/scout.md"
        )
        assert "scout" in agent[0].text
    assert not [m for m in _warned(caplog) if "gateway target" in m]
