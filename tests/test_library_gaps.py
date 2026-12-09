"""What a library hook says beyond a line and a text: a row's extra data, a content's own
media type, a miss's reason, and no query on its addresses (RES-22 to RES-25)."""

from __future__ import annotations

import base64
import json
import logging

import mcp_types
import pytest
from fastmcp import Client
from fastmcp.resources import ResourceContent, ResourceResult
from gateway_server import over_http
from library_server import served
from mcp.shared.exceptions import MCPError
from skill_server import read_directory, read_json, request

from kubed.mcp import QuickMCP
from kubed.mcp.resources import Entry, Library, NotFound, collection, item, special

pytestmark = pytest.mark.unit

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
META = {"com.example.notes/pinned": True, "com.example.notes/words": 12}
CLOSED = "the shelf is closed"
NO_QUERY = "a library address takes no query"


class Shelf(Library):
    scheme = "notes"

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.closed: str | None = None
        # Kept and returned on every read: serving one must never change it.
        self.linked = ResourceContent("see notes://shelf/a", mime_type="text/x-note")
        self.both = ResourceResult(
            [
                ResourceContent("see notes://shelf/a", mime_type="text/plain"),
                ResourceContent(b"notes://shelf/a", mime_type="application/x-raw"),
            ]
        )

    @collection("shelf", description="The shelf.")
    def shelf(self, caller):
        self.calls.append(("shelf",))
        if self.closed is not None:
            raise NotFound(self.closed)
        return [
            Entry("shelf/a", "a", "first", meta=META),
            Entry("shelf/b", "b", "second"),
        ]

    @item("shelf/{note_id}", description="One note.", mime_type="text/markdown")
    def note(self, caller, note_id):
        self.calls.append(("note", note_id))
        if note_id == "png":
            return ResourceContent(
                PNG, mime_type="image/png", meta={"com.example.notes/w": 1}
            )
        if note_id == "csv":
            return ResourceContent("a,b", mime_type="text/csv")
        if note_id == "linked":
            return self.linked
        if note_id == "both":
            return self.both
        if note_id == "archived":
            raise NotFound("it was archived")
        if note_id == "bare":
            raise NotFound()
        if note_id == "blank":
            raise NotFound("")
        if note_id == "boom":
            raise RuntimeError("secret detail")
        return f"note {note_id}"

    @special("shelf/_next", description="The next one.")
    def next(self, caller):
        self.calls.append(("next",))
        return "next"

    @item("about")
    def about(self, caller):
        self.calls.append(("about",))
        return "about"


def miss(uri: str, reason: str | None = None) -> str:
    return f"Resource not found: {uri!r}" + (f": {reason}" if reason else "")


async def missed(client: Client, uri: str) -> mcp_types.ErrorData:
    """The error ``resources/read`` of ``uri`` answers, and the ``read_resource`` tool
    saying the same."""
    with pytest.raises(MCPError) as caught:
        await client.read_resource(uri)
    tool = await client.call_tool("read_resource", {"uri": uri}, raise_on_error=False)
    assert tool.is_error
    assert tool.content[0].text == caught.value.error.message
    return caught.value.error


# ---- RES-22: an entry's meta is its row's _meta ------------------------------------


async def test_an_entrys_meta_is_its_rows_meta_in_the_json_index_and_the_directory():
    async with Client(served(Shelf()).server) as client:
        rows = await read_json(client, "notes://shelf/_index.json")
        page = await read_directory(client, uri="notes://shelf")
        md = (await client.read_resource("notes://shelf/_index.md"))[0].text
        tool = await client.call_tool(
            "read_resource", {"uri": "notes://shelf/_index.json"}
        )
    assert [r["uri"] for r in rows] == [
        "notes://shelf/a",
        "notes://shelf/b",
        "notes://shelf/_next",
    ]
    assert rows[0]["_meta"] == META
    assert ["_meta" in r for r in rows] == [True, False, False]
    assert page["resources"] == rows
    assert json.loads(tool.content[0].text) == rows
    assert md == (
        "notes://shelf/a: first\n"
        "notes://shelf/b: second\n"
        "notes://shelf/_next: The next one.\n"
        "notes://shelf/{note_id}: One note.\n"
    )


async def test_an_entrys_meta_reaches_a_client_behind_a_gateway():
    async with over_http(served(Shelf()), header="kb+") as client:
        page = await read_directory(client, uri="kb+notes://shelf")
        rows = await read_json(client, "kb+notes://shelf/_index.json")
    assert page["resources"][0]["_meta"] == META
    assert rows[0]["_meta"] == META
    assert rows[0]["uri"] == "kb+notes://shelf/a"


@pytest.mark.parametrize("meta", [None, {}])
def test_no_meta_is_no_meta(meta):
    assert Entry("shelf/a", meta=meta).meta is None


def test_an_entry_with_meta_is_still_a_value():
    one = Entry("shelf/a", meta={"com.example.notes/n": [1, {"a": None}]})
    assert one == Entry("shelf/a", meta={"com.example.notes/n": [1, {"a": None}]})
    assert one != Entry("shelf/a")
    assert len({one, Entry("shelf/a")}) == 2  # hashable, its meta or not


@pytest.mark.parametrize(
    "key",
    [
        "com.example.notes/pinned",
        "io.kubed.notes/size",
        "org.example/a_b.c-d",
        "a1.b-2/x",
        "com.example/9",
    ],
)
def test_a_namespaced_key_is_taken(key):
    assert Entry("shelf/a", meta={key: 1}).meta == {key: 1}


@pytest.mark.parametrize(
    ("meta", "reason"),
    [
        ({"pinned": True}, "is not '<reverse-domain>/<name>'"),
        ({"notes/pinned": True}, "is not '<reverse-domain>/<name>'"),
        ({"com.example.notes/": True}, "is not '<reverse-domain>/<name>'"),
        ({"com.example.notes/-x": True}, "is not '<reverse-domain>/<name>'"),
        ({"com.example.notes/x-": True}, "is not '<reverse-domain>/<name>'"),
        ({"com..notes/x": True}, "is not '<reverse-domain>/<name>'"),
        ({"com.-x/y": True}, "is not '<reverse-domain>/<name>'"),
        ({"1com.example/y": True}, "is not '<reverse-domain>/<name>'"),
        ({"com.example/a/b": True}, "is not '<reverse-domain>/<name>'"),
        ({1: True}, "is not '<reverse-domain>/<name>'"),
        ({"io.kubed/agent": {}}, "io.kubed/ is kubed-mcp's own"),
        ({"IO.Kubed/x": {}}, "io.kubed/ is kubed-mcp's own"),
        ({"io.modelcontextprotocol/x": 1}, "is MCP's"),
        ({"dev.mcp/x": 1}, "is MCP's"),
        ({"a.MCP.b/x": 1}, "is MCP's"),
        ({"com.example/x": {1, 2}}, "is not JSON"),
        ({"com.example/x": float("nan")}, "is not JSON"),
        (["com.example/x"], "is a dict"),
    ],
)
def test_a_meta_that_is_not_namespaced_json_is_refused(meta, reason):
    with pytest.raises(ValueError, match=r"^Entry 'shelf/a' meta: ") as caught:
        Entry("shelf/a", meta=meta)
    assert reason in str(caught.value)


@pytest.mark.parametrize(
    "key", ["mcp.dev/x", "com.mcp/x", "org.modelcontextprotocol.a/x"]
)
def test_a_label_of_mcps_is_mcps_in_any_place(key):
    with pytest.raises(ValueError, match="is MCP's"):
        Entry("shelf/a", meta={key: 1})
    assert Entry("shelf/a", meta={"com.mcpnotes/x": 1}).meta == {"com.mcpnotes/x": 1}


async def test_a_hook_whose_meta_is_refused_fails_its_read_quietly_to_the_client():
    class Bad(Library):
        scheme = "bad"

        @collection("all")
        def everything(self, caller):
            return [Entry("all/a", meta={"pinned": True})]

    async with Client(served(Bad()).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource("bad://all/_index.json")
    assert caught.value.error.message == "Internal server error"
    assert "pinned" not in str(caught.value)


# ---- RES-23: a hook's content keeps its own media type -----------------------------


async def test_a_hooks_content_is_served_with_its_own_media_type():
    async with Client(served(Shelf()).server) as client:
        png = (await client.read_resource("notes://shelf/png"))[0]
        csv = (await client.read_resource("notes://shelf/csv"))[0]
        plain = (await client.read_resource("notes://shelf/plain"))[0]
        tool = await client.call_tool("read_resource", {"uri": "notes://shelf/png"})
    assert png.mime_type == "image/png"
    assert base64.b64decode(png.blob) == PNG
    assert png.meta == {"com.example.notes/w": 1}
    assert (csv.mime_type, csv.text) == ("text/csv", "a,b")
    # A str is still served with the node's type.
    assert (plain.mime_type, plain.text) == ("text/markdown", "note plain")
    assert tool.content[0].type == "image"
    assert tool.content[0].mime_type == "image/png"
    assert base64.b64decode(tool.content[0].data) == PNG


async def test_a_hooks_result_is_served_whole_and_only_its_text_is_prefixed():
    shelf = Shelf()
    mcp = served(shelf)
    async with over_http(mcp, header="kb+") as client:
        both = await request(client, "resources/read", uri="kb+notes://shelf/both")
        linked = await request(client, "resources/read", uri="kb+notes://shelf/linked")
        tool = await client.call_tool("read_resource", {"uri": "kb+notes://shelf/both"})
    assert [c["mimeType"] for c in both["contents"]] == [
        "text/plain",
        "application/x-raw",
    ]
    assert both["contents"][0]["text"] == "see kb+notes://shelf/a"
    assert base64.b64decode(both["contents"][1]["blob"]) == b"notes://shelf/a"
    assert [c["uri"] for c in both["contents"]] == ["kb+notes://shelf/both"] * 2
    assert linked["contents"][0]["text"] == "see kb+notes://shelf/a"
    assert linked["contents"][0]["mimeType"] == "text/x-note"
    assert tool.content[0].text == "see kb+notes://shelf/a"
    # What the hook returned is served, never changed: a plain read is plain.
    async with Client(mcp.server) as client:
        assert (await client.read_resource("notes://shelf/both"))[
            0
        ].text == "see notes://shelf/a"
        assert (await client.read_resource("notes://shelf/linked"))[
            0
        ].text == "see notes://shelf/a"
    assert shelf.linked.content == "see notes://shelf/a"
    assert shelf.both.contents[0].content == "see notes://shelf/a"


# ---- RES-24: a NotFound's reason is in the miss ------------------------------------


async def test_an_items_reason_is_in_the_miss():
    uri = "notes://shelf/archived"
    async with Client(served(Shelf()).server) as client:
        error = await missed(client, uri)
    assert error.code == -32602
    assert error.message == miss(uri, "it was archived")
    assert error.data == {"uri": uri}


def test_a_notfounds_reason_is_its_text_or_none():
    assert NotFound("it was archived").reason == "it was archived"
    assert NotFound().reason is None
    assert NotFound("").reason is None


@pytest.mark.parametrize("note", ["bare", "blank"])
async def test_a_notfound_with_no_reason_is_the_plain_miss(note):
    uri = f"notes://shelf/{note}"
    async with Client(served(Shelf()).server) as client:
        error = await missed(client, uri)
    assert error.message == miss(uri)


@pytest.mark.parametrize(
    "uri", ["notes://shelf/_index.md", "notes://shelf/_index.json", "notes://shelf"]
)
async def test_a_collections_reason_is_in_the_miss(uri):
    shelf = Shelf()
    shelf.closed = CLOSED
    async with Client(served(shelf).server) as client:
        error = await missed(client, uri)
    assert error.code == -32602
    assert error.message == miss(uri, CLOSED)
    assert error.data == {"uri": uri}


async def test_a_collections_reason_is_in_the_directory_miss():
    shelf = Shelf()
    shelf.closed = CLOSED
    async with Client(served(shelf).server) as client:
        with pytest.raises(MCPError) as caught:
            await read_directory(client, uri="notes://shelf")
        shelf.closed = ""
        with pytest.raises(MCPError) as bare:
            await read_directory(client, uri="notes://shelf")
    assert caught.value.error.code == -32602
    assert caught.value.error.message == f"Directory not found: {CLOSED}"
    assert bare.value.error.message == "Directory not found"


@pytest.mark.parametrize(
    ("sent", "closed"),
    [
        ("kb+notes://shelf/archived", None),
        ("kb+notes://shelf", CLOSED),
        ("kb+notes://shelf/_index.md", CLOSED),
    ],
)
async def test_a_reason_names_the_address_as_sent_behind_a_gateway(sent, closed):
    shelf = Shelf()
    shelf.closed = closed
    async with over_http(served(shelf), header="kb+") as client:
        error = await missed(client, sent)
    assert error.message == miss(sent, closed or "it was archived")
    assert error.data == {"uri": sent}


async def test_a_reason_is_a_quiet_miss(caplog):
    shelf = Shelf()
    shelf.closed = CLOSED
    caplog.set_level(logging.DEBUG)
    async with Client(served(shelf).server) as client:
        await missed(client, "notes://shelf/archived")
        await missed(client, "notes://shelf/_index.md")
        await missed(client, "notes://shelf")
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_completion_of_a_collection_with_a_reason_is_empty():
    shelf = Shelf()
    shelf.closed = CLOSED
    ref = mcp_types.ResourceTemplateReference(
        type="ref/resource", uri="notes://shelf/{note_id}"
    )
    async with Client(served(shelf).server) as client:
        got = await client.complete(ref, {"name": "note_id", "value": ""})
    assert got.values == []
    assert shelf.calls == [("shelf",)]


@pytest.mark.parametrize("mask", [False, True])
async def test_an_item_hook_that_raises_is_an_internal_error_and_logged(mask, caplog):
    caplog.set_level(logging.ERROR)
    mcp = QuickMCP("t", mask_error_details=mask)
    mcp.add_library(Shelf())
    async with Client(mcp.server) as client:
        error = await missed(client, "notes://shelf/boom")
    assert error.code == -32603
    assert error.message == "Internal server error"
    assert any(
        r.exc_info and "secret detail" in str(r.exc_info[1]) for r in caplog.records
    )


# ---- RES-25: a query on a library address is a miss --------------------------------

QUERIED = [
    "notes://shelf/a?x=1",
    "notes://shelf/a?",
    "notes://shelf/a?wait=5s",
    "notes://shelf/_next?x=1",
    "notes://about?x=1",
    "notes://shelf/_index.md?x=1",
    "notes://shelf/_index.json?x=1",
    "notes://shelf?x=1",
]


@pytest.mark.parametrize("uri", QUERIED)
async def test_a_query_on_a_library_address_is_a_miss_naming_it(uri):
    shelf = Shelf()
    async with Client(served(shelf).server) as client:
        error = await missed(client, uri)
    assert error.code == -32602
    assert error.message == miss(uri, NO_QUERY)
    assert error.data == {"uri": uri}
    assert shelf.calls == []


async def test_a_query_on_a_folder_is_no_directory():
    shelf = Shelf()
    async with Client(served(shelf).server) as client:
        with pytest.raises(MCPError) as caught:
            await read_directory(client, uri="notes://shelf?x=1")
    assert caught.value.error.code == -32602
    assert caught.value.error.message == f"Directory not found: {NO_QUERY}"
    assert shelf.calls == []


@pytest.mark.parametrize(
    "sent",
    ["kb+notes://shelf/a?x=1", "kb+notes://shelf?x=1", "kb+notes://shelf/_index.md?x"],
)
async def test_a_query_behind_a_gateway_is_named_as_sent(sent):
    shelf = Shelf()
    async with over_http(served(shelf), header="kb+") as client:
        error = await missed(client, sent)
    assert error.message == miss(sent, NO_QUERY)
    assert error.data == {"uri": sent}
    assert shelf.calls == []


async def test_a_fragment_is_no_query():
    async with Client(served(Shelf()).server) as client:
        got = await client.read_resource("notes://shelf/a#top")
    assert got[0].text == "note a"


async def test_a_query_on_the_servers_own_resource_is_its_own():
    mcp = served(Shelf())

    @mcp.resource("own://items{?q}")
    def own(q: str = "none") -> str:
        return f"own {q}"

    async with Client(mcp.server) as client:
        got = await client.read_resource("own://items?q=x")
    assert got[0].text == "own x"
