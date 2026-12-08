"""A server's libraries behind a gateway: the schemes its prefix rule covers (GW-11,
GW-13, RES-13, RES-14)."""

from __future__ import annotations

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from gateway_server import over_http
from skill_server import request

from kubed.mcp import QuickMCP
from kubed.mcp.gateway import SCHEMES, _schemes_of, prefixed, unprefixed
from kubed.mcp.protocol import MCPError
from kubed.mcp.resources import Entry, Library, collection, item, special

pytestmark = pytest.mark.unit


class Mail(Library):
    scheme = "mail"

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    @collection("inbox", description="The mail.")
    def inbox(self, caller):
        self.calls.append(("inbox", caller.prefix))
        return [Entry("inbox/a", "a"), Entry("inbox/b")]

    @item("inbox/{message_id}", description="One message.")
    def message(self, caller, message_id):
        self.calls.append(("message", message_id, caller.prefix))
        if message_id == "own":
            return f"see {caller.prefix or ''}mail://inbox/_next"
        if message_id == "json":
            return {"next": "mail://inbox/_next"}
        if message_id == "bytes":
            return b"mail://inbox/_next"
        if message_id == "skill":
            return "see skill://lib/guide/SKILL.md"
        return f"message {message_id}; next mail://inbox/_next"

    @special("inbox/_next", description="Takes the next one.", listed=False)
    def cursor(self, caller):
        self.calls.append(("cursor", caller.prefix))
        return "next"

    @item("{owner}/files/{+path}", description="A file.")
    def file(self, caller, owner, path):
        self.calls.append(("file", owner, path, caller.prefix))
        return path


class Post(Library):
    scheme = "post"

    @item("box/{n}")
    def box(self, caller, n):
        return n


def mailed(*more: Library) -> tuple[Mail, QuickMCP]:
    mail = Mail()
    mcp = QuickMCP("t")
    mcp.add_library(mail)
    for library in more:
        mcp.add_library(library)
    return mail, mcp


def test_the_schemes_of_a_server():
    assert _schemes_of(None) == SCHEMES
    assert _schemes_of(QuickMCP("t").server) == SCHEMES
    _, mcp = mailed(Post())
    assert _schemes_of(mcp.server) == (*SCHEMES, "mail", "post")
    assert _schemes_of(FastMCP("x")) == SCHEMES


async def test_the_public_helpers_know_the_requests_server():
    _, mcp = mailed()
    seen: list[str] = []

    @mcp.tool
    def probe() -> str:
        seen.append(prefixed("mail://inbox/a", "kb+"))
        seen.append(unprefixed("kb+mail://inbox/a", "kb+"))
        return "ok"

    async with over_http(mcp, header="kb+") as client:
        await client.call_tool("probe", {})
    assert seen == ["kb+mail://inbox/a", "mail://inbox/a"]
    assert prefixed("mail://inbox/a", "kb+") == "mail://inbox/a"
    assert unprefixed("kb+mail://inbox/a", "kb+") == "kb+mail://inbox/a"


# ---- incoming addresses (GW-4, RES-13) ---------------------------------------------

READS_BACK = [
    ("resources/read", "kb+mail://inbox/a", "mail://inbox/a"),
    ("resources/read", "kb+mail://inbox/_next", "mail://inbox/_next"),
    ("resources/read", "kb+mail://inbox/_index.md", "mail://inbox/_index.md"),
    ("resources/read", "kb+mail://inbox/_index.json", "mail://inbox/_index.json"),
    ("resources/read", "kb+mail://alice/files/x/y.md", "mail://alice/files/x/y.md"),
    ("resources/read", "kb+mail://inbox/./a", "mail://inbox/a"),
    ("resources/directory/read", "kb+mail://inbox", "mail://inbox"),
]


@pytest.mark.parametrize(("method", "sent", "plain"), READS_BACK)
async def test_every_library_address_reads_back_under_the_prefix(method, sent, plain):
    _, mcp = mailed()
    async with over_http(mcp, header="kb+") as client:
        got = await request(client, method, uri=sent)
        want = await request(client, method, uri=plain)
    if method == "resources/read":
        assert got["contents"]
        assert [c["uri"] for c in got["contents"]] == [sent] * len(got["contents"])
        assert [c["uri"] for c in want["contents"]] == [plain] * len(want["contents"])
        got = {**got, "contents": [{**c, "uri": plain} for c in got["contents"]]}
    assert got == want


async def test_a_hook_sees_the_plain_address():
    mail, mcp = mailed()
    async with over_http(mcp, header="kb+") as client:
        await request(client, "resources/read", uri="kb+mail://inbox/a")
        await request(client, "resources/read", uri="kb+mail://alice/files/x/y.md")
    assert mail.calls == [("message", "a", "kb+"), ("file", "alice", "x/y.md", "kb+")]


@pytest.mark.parametrize(
    ("header", "sent"),
    [
        ("kb+", "n8n+mail://inbox/a"),
        (None, "kb+mail://inbox/a"),
        ("kb+", "kb+mail://alice/files/a%2Fb"),
        ("kb+", "kb+mail://inbox/../../x"),
    ],
)
async def test_a_prefixed_library_address_elsewhere_is_a_miss_as_sent(header, sent):
    mail, mcp = mailed()
    async with over_http(mcp, header=header) as client:
        with pytest.raises(MCPError) as caught:
            await request(client, "resources/read", uri=sent)
    error = caught.value.error
    assert error.code == -32602
    assert error.data == {"uri": sent}
    assert error.message == f"Resource not found: {sent!r}"
    assert mail.calls == []


async def test_a_prefixed_folder_names_its_index_as_sent():
    sent = "kb+mail://inbox"
    hint = (
        f"Resource not found: {sent!r}. {sent} is a folder: read {sent}/_index.md "
        "to list it."
    )
    _, mcp = mailed()
    async with over_http(mcp, header="kb+") as client:
        with pytest.raises(MCPError) as caught:
            await request(client, "resources/read", uri=sent)
        with pytest.raises(ToolError) as tool:
            await client.call_tool("read_resource", {"uri": sent})
    assert caught.value.error.message == hint
    assert str(tool.value) == hint


async def test_the_read_resource_tool_takes_the_prefix():
    _, mcp = mailed()
    async with over_http(mcp, header="kb+") as client:
        result = await client.call_tool("read_resource", {"uri": "kb+mail://inbox/b"})
    assert result.content[0].text.startswith("message b")


async def test_a_library_added_while_connected_is_taken_at_once():
    mcp = QuickMCP("t")
    async with over_http(mcp, header="kb+") as client:
        mcp.add_library(Mail())  # logs that its directory read is unbound (#178)
        got = await request(client, "resources/read", uri="kb+mail://inbox/a")
    assert got["contents"][0]["text"].startswith("message a")


async def test_without_a_prefix_a_library_address_still_loses_its_dot_segments():
    _, mcp = mailed()
    async with over_http(mcp) as client:
        got = await request(client, "resources/read", uri="mail://inbox/x/../a")
        with pytest.raises(MCPError):
            await request(client, "resources/read", uri="mail://alice/files/a%2Fb")
    assert got["contents"][0]["text"].startswith("message a")
