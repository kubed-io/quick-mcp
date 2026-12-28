"""A collection's address is a folder, and kubed-mcp's names are no item's (RES-2, RES-8)."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from fastmcp import Client
from fastmcp.server.middleware import Middleware
from library_server import Notes, served
from mcp.shared.exceptions import MCPError
from plugin_server import copy
from skill_server import ExtensionParams, read_directory

from kubed.mcp import QuickMCP
from kubed.mcp._libraries import _LIBRARIES
from kubed.mcp.protocol import AdvertiseLegacyExtensions
from kubed.mcp.resources import (
    Entry,
    Library,
    LibraryError,
    NotFound,
    collection,
    item,
    special,
)
from kubed.mcp.skills import DIRECTORY_READ, ReadTheIndex

pytestmark = pytest.mark.unit


class Box(Library):
    scheme = "box"

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.listing = [Entry("inbox/a", "a", "first\nline"), Entry("inbox/b")]

    @collection("inbox", description="The mail.")
    def mail(self, caller):
        self.calls.append(("mail",))
        if isinstance(self.listing, Exception):
            raise self.listing
        return self.listing

    @item("inbox/{message_id}", description="One message.")
    def message(self, caller, message_id):
        self.calls.append(("message", message_id))
        return f"message {message_id}"

    @special("inbox/_next", description="Takes the next one.", listed=False)
    def cursor(self, caller):
        self.calls.append(("cursor",))
        return "next"

    @special("inbox/_count", description="How many.")
    def count(self, caller):
        self.calls.append(("count",))
        return "2"

    @collection("{owner}/files", description="Their files.")
    def files(self, caller, owner):
        self.calls.append(("files", owner))
        return [Entry(f"{owner}/files/f1")]

    @item("{owner}/files/{+path}", description="A file.")
    def file(self, caller, owner, path):
        self.calls.append(("file", owner, path))
        return path

    @item("{owner}/{kind}", description="A thing of theirs.")
    def thing(self, caller, owner, kind):
        self.calls.append(("thing", owner, kind))
        return f"{owner} {kind}"

    @item("schema", description="The schema.")
    def schema(self, caller):
        self.calls.append(("schema",))
        return "schema"


async def read(client: Client, uri: str) -> str:
    return (await client.read_resource(uri))[0].text


FILES_INDEX = "box://alice/files/f1: A file.\nbox://alice/files/{path*}: A file.\n"


async def test_a_collections_address_is_never_an_item():
    box = Box()
    async with Client(served(box).server) as client:
        assert await read(client, "box://alice/files") == FILES_INDEX
        # The folder's read asks the hook once, for its index; no item is read.
        assert box.calls == [("files", "alice")]
        box.calls.clear()
        assert await read(client, "box://alice/other") == "alice other"
        assert await read(client, "box://alice/files/x/y") == "x/y"


async def test_two_folder_reads_at_once_each_run_the_hook_once():
    box = Box()
    async with Client(served(box).server) as client:
        texts = await asyncio.gather(
            read(client, "box://alice/files"), read(client, "box://alice/files")
        )
    assert texts == [FILES_INDEX, FILES_INDEX]
    assert box.calls == [("files", "alice"), ("files", "alice")]


@pytest.mark.parametrize(
    ("uri", "message"),
    [
        ("box://alice/files/", "Resource not found: 'box://alice/files/'"),
        ("box://alice/files#f", "Resource not found: 'box://alice/files#f'"),
        (
            "box://alice/files?x=1",
            "Resource not found: 'box://alice/files?x=1': "
            "a library address takes no query",
        ),
    ],
)
async def test_a_folder_address_that_names_no_folder_reads_no_index(uri, message):
    box = Box()
    async with Client(served(box).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource(uri)
    error = caught.value.error
    assert (error.code, error.message, error.data) == (-32602, message, {"uri": uri})
    assert box.calls == []


@pytest.mark.parametrize("name", ["_index.md", "_index.json", "_manifest"])
async def test_kubed_names_are_never_an_items_value(name):
    box = Box()
    async with Client(served(box).server) as client:
        for uri in (
            f"box://alice/files/x/{name}",
            f"box://alice/{name}",
            "box://inbox/_manifest",
            "box://alice/_manifest?x=1",
            "box://alice/_manifest#frag",
        ):
            with pytest.raises(MCPError) as caught:
                await client.read_resource(uri)
            assert caught.value.error.code == -32602
    assert box.calls == []


async def test_entries_still_finds_a_collection_and_only_one():
    box = Box()
    libraries = _LIBRARIES[served(box).server]
    assert await libraries.entries("box://inbox") == box.listing
    assert await libraries.entries("box://inbox/a") is None
    assert await libraries.entries("box://schema") is None


def folder_of(box: Library):
    return _LIBRARIES[served(box).server].folder


async def test_a_folders_rows_are_the_hooks_entries_then_its_own_nodes():
    found = await folder_of(Box())("box://inbox")
    assert found.rows == [
        {"uri": "box://inbox/a", "name": "a", "description": "first\nline"},
        {"uri": "box://inbox/b", "name": "inbox/b", "description": "One message."},
        {"uri": "box://inbox/_count", "name": "count", "description": "How many."},
    ]


async def test_the_hooks_order_is_kept_and_a_repeat_dropped():
    box = Box()
    box.listing = [Entry("inbox/b"), Entry("inbox/a"), Entry("inbox/b")]
    rows = (await folder_of(box)("box://inbox")).rows
    assert [r["uri"] for r in rows] == [
        "box://inbox/b",
        "box://inbox/a",
        "box://inbox/_count",
    ]


async def test_an_unlisted_special_is_in_no_folder():
    box = Box()
    box.listing = [Entry("inbox/_next")]
    found = await folder_of(box)("box://inbox")
    assert "box://inbox/_next" not in [r["uri"] for r in found.rows]
    assert all("_next" not in t["uriTemplate"] for t in found.templates)
    assert ("cursor",) not in box.calls


async def test_a_listed_entry_is_not_repeated_as_a_node():
    box = Box()
    box.listing = [Entry("inbox/_count", description="mine")]
    rows = (await folder_of(box)("box://inbox")).rows
    assert [(r["uri"], r["description"]) for r in rows] == [
        ("box://inbox/_count", "mine")
    ]


async def test_a_folders_templates_name_its_items():
    folder = folder_of(Box())
    assert (await folder("box://inbox")).templates == [
        {
            "uriTemplate": "box://inbox/{message_id}",
            "name": "message",
            "description": "One message.",
        }
    ]
    files = await folder("box://alice/files")
    assert files.templates == [
        {
            "uriTemplate": "box://alice/files/{path*}",
            "name": "file",
            "description": "A file.",
        }
    ]
    assert [r["uri"] for r in files.rows] == ["box://alice/files/f1"]


class Shelf(Library):
    scheme = "shelf"

    def __init__(self) -> None:
        self.listing = [Entry("shelf/sub")]

    @collection("shelf")
    def shelf(self, caller):
        return self.listing

    @collection("shelf/sub", description="A sub-shelf.")
    def sub(self, caller):
        return []


async def test_an_entry_at_a_folder_is_a_directory_row():
    shelf = Shelf()
    folder = folder_of(shelf)
    assert (await folder("shelf://shelf")).rows == [
        {
            "uri": "shelf://shelf/sub",
            "name": "shelf/sub",
            "description": "A sub-shelf.",
            "mimeType": "inode/directory",
        }
    ]
    shelf.listing = []
    assert (await folder("shelf://shelf")).rows == [
        {
            "uri": "shelf://shelf/sub",
            "name": "sub",
            "description": "A sub-shelf.",
            "mimeType": "inode/directory",
        }
    ]


@pytest.mark.parametrize("uri", ["box://schema", "box://inbox/a", "box://inbox/"])
async def test_no_folder_is_none_by_address(uri):
    assert await folder_of(Box())(uri) is None


async def test_no_folder_is_none_elsewhere():
    box = Box()
    folder = folder_of(box)
    assert await folder("box://other") is None
    assert await folder("other://inbox") is None
    box.listing = None
    assert await folder("box://inbox") is None
    box.listing = NotFound("x")
    with pytest.raises(NotFound, match=r"^x$"):  # raised on, for its reason (RES-24)
        await folder("box://inbox")


async def test_folder_runs_the_hook_once_and_caches_nothing():
    box = Box()
    folder = folder_of(box)
    await folder("box://inbox")
    assert box.calls == [("mail",)]
    await folder("box://inbox")
    assert box.calls == [("mail",), ("mail",)]


async def test_a_raising_hook_is_an_internal_error_and_logged(caplog):
    box = Box()
    box.listing = RuntimeError("secret detail")
    caplog.set_level(logging.ERROR, logger="kubed.mcp.resources")
    with pytest.raises(MCPError) as caught:
        await folder_of(box)("box://inbox")
    assert caught.value.error.code == -32603
    assert caught.value.error.message == "Internal server error"
    assert "secret detail" not in str(caught.value)
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "inbox" in record.getMessage() and "Box" in record.getMessage()
    assert record.exc_info[1] is box.listing


async def read_mime(client: Client, uri: str) -> tuple[str, str]:
    [content] = await client.read_resource(uri)
    return content.mime_type, content.text


async def test_a_folders_index_md():
    async with Client(served(Box()).server) as client:
        mime, text = await read_mime(client, "box://inbox/_index.md")
    assert mime == "text/markdown"
    assert text == (
        "box://inbox/a: first line\n"
        "box://inbox/b: One message.\n"
        "box://inbox/_count: How many.\n"
        "box://inbox/{message_id}: One message.\n"
    )


async def test_a_folders_index_json():
    box = Box()
    expected = (await folder_of(box)("box://inbox")).rows
    async with Client(served(box).server) as client:
        mime, text = await read_mime(client, "box://inbox/_index.json")
    assert mime == "application/json"
    assert json.loads(text) == expected


async def test_a_templated_folders_index():
    async with Client(served(Box()).server) as client:
        text = await read(client, "box://alice/files/_index.md")
    assert text == (
        "box://alice/files/f1: A file.\nbox://alice/files/{path*}: A file.\n"
    )


async def test_an_index_runs_the_hook_once_and_a_lookup_none():
    box = Box()
    mcp = served(box)

    class Quiet(Middleware):
        pass

    mcp.server.add_middleware(Quiet())
    async with Client(mcp.server) as client:
        await client.read_resource("box://inbox/_index.md")
    assert box.calls == [("mail",)]
    await mcp.server.get_resource("box://inbox/_index.md")
    assert box.calls == [("mail",)]


@pytest.mark.parametrize(
    "uri,listing",
    [
        ("box://schema/_index.md", [Entry("inbox/a")]),
        ("box://inbox/a/_index.md", [Entry("inbox/a")]),
        ("box://inbox/_index.json", None),
    ],
)
async def test_an_index_beside_no_folder_is_a_miss(uri, listing):
    box = Box()
    box.listing = listing
    async with Client(served(box).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource(uri)
    assert caught.value.error.code == -32602
    assert caught.value.error.message == f"Resource not found: {uri!r}"
    assert caught.value.error.data == {"uri": uri}


async def test_an_empty_folders_index_is_a_quiet_miss(caplog):
    box = Box()
    box.listing = None
    uri = "box://inbox/_index.md"
    caplog.set_level(logging.DEBUG)
    async with Client(served(box).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource(uri)
    assert caught.value.error.code == -32602
    assert caught.value.error.message == f"Resource not found: {uri!r}"
    assert caught.value.error.data == {"uri": uri}
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_an_index_of_a_raising_hook_is_masked():
    box = Box()
    box.listing = RuntimeError("secret detail")
    async with Client(served(box).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource("box://inbox/_index.md")
    assert caught.value.error.code == -32603
    assert caught.value.error.message == "Internal server error"
    assert "secret detail" not in str(caught.value)


# ---- directory read and the folder's miss, with or without a plugin (RES-8, SKL-14) ----

FOLDERS = "io.kubed/resources"
INBOX_INDEX = (
    "box://inbox/a: first line\n"
    "box://inbox/b: One message.\n"
    "box://inbox/_count: How many.\n"
    "box://inbox/{message_id}: One message.\n"
)


def holders(server) -> list[str]:
    return [
        i
        for i, bound in server._extension_methods.items()
        if "resources/directory/read" in bound
    ]


def count(server, kind) -> int:
    return sum(isinstance(m, kind) for m in server.middleware)


async def test_a_library_only_server_answers_directory_read():
    box = Box()
    async with Client(served(box).server) as client:
        page = await read_directory(client, uri="box://inbox")
        assert page["resultType"] == "complete"
        assert [r["uri"] for r in page["resources"]] == [
            "box://inbox/a",
            "box://inbox/b",
            "box://inbox/_count",
        ]
        box.listing = [Entry(f"inbox/m{i}") for i in range(149)]
        first = await read_directory(client, uri="box://inbox")
        assert len(first["resources"]) == 100
        assert first["nextCursor"] == "100"
        last = await read_directory(client, uri="box://inbox", cursor="100")
        assert len(last["resources"]) == 50
        assert "nextCursor" not in last
        for params, message in (
            ({"uri": "box://inbox/"}, "Directory not found"),
            ({"uri": "box://schema"}, "Directory not found"),
            ({"uri": "box://inbox", "cursor": "0"}, "Invalid directory cursor"),
        ):
            with pytest.raises(MCPError) as caught:
                await read_directory(client, **params)
            assert caught.value.error.code == -32602
            assert caught.value.error.message == message


async def test_a_folders_own_address_reads_as_its_index():
    async with Client(served(Box()).server) as client:
        (content,) = await client.read_resource("box://inbox")
        result = await client.call_tool("read_resource", {"uri": "box://inbox"})
    assert str(content.uri) == "box://inbox"
    assert content.mime_type == "text/markdown"
    assert content.text == INBOX_INDEX
    assert result.content[0].text == INBOX_INDEX


@pytest.mark.parametrize("listing", [None, NotFound()])
async def test_a_folder_the_hook_denies_is_the_plain_miss(listing):
    box = Box()
    box.listing = listing
    async with Client(served(box).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource("box://inbox")
        assert caught.value.error.message == "Resource not found: 'box://inbox'"
        result = await client.call_tool(
            "read_resource", {"uri": "box://inbox"}, raise_on_error=False
        )
        assert result.content[0].text == "Resource not found: 'box://inbox'"


async def test_a_folder_of_a_raising_hook_is_masked():
    box = Box()
    box.listing = RuntimeError("secret detail")
    async with Client(served(box).server) as client:
        with pytest.raises(MCPError) as caught:
            await read_directory(client, uri="box://inbox")
        assert caught.value.error.code == -32603
        assert caught.value.error.message == "Internal server error"
        with pytest.raises(MCPError) as caught:
            await client.read_resource("box://inbox")
        assert caught.value.error.code == -32603
        assert caught.value.error.message == "Internal server error"
        result = await client.call_tool(
            "read_resource", {"uri": "box://inbox"}, raise_on_error=False
        )
        assert result.is_error
        assert "Internal server error" in result.content[0].text
        assert "secret detail" not in result.content[0].text
        assert "secret detail" not in str(caught.value)


class Other(Library):
    scheme = "other"

    @collection("things")
    def things(self, caller):
        return []


async def test_the_extension_is_added_once_with_the_first_library():
    bare = QuickMCP("t")
    assert FOLDERS not in bare.server._extensions
    assert holders(bare.server) == []
    assert count(bare.server, ReadTheIndex) == 0
    assert count(bare.server, AdvertiseLegacyExtensions) == 0
    mcp = served(Box(), Other())
    server = mcp.server
    assert list(server._extensions).count(FOLDERS) == 1
    assert holders(server) == [FOLDERS]
    assert count(server, ReadTheIndex) == 1
    declaring = [
        m
        for m in server.middleware
        if isinstance(m, AdvertiseLegacyExtensions) and FOLDERS in m._declared
    ]
    assert len(declaring) == 1
    assert declaring[0]._declared[FOLDERS] == {"directoryRead": True}
    async with Client(server) as client:
        extensions = client.session.server_capabilities.extensions or {}
    assert extensions[FOLDERS] == {"directoryRead": True}


async def test_a_refused_library_adds_no_extension():
    class Bad(Library):
        scheme = "skill"

        @collection("x")
        def x(self, caller):
            return []

    mcp = QuickMCP("t")
    server = mcp.server
    before = (
        list(server._extensions),
        list(server.middleware),
        list(server.providers),
    )
    with pytest.raises(ValueError):
        mcp.add_library(Bad())
    assert (
        list(server._extensions),
        list(server.middleware),
        list(server.providers),
    ) == before


def test_an_unbindable_library_adds_nothing():
    # The server's directory read was bound by hand (#178's review): FastMCP refuses
    # the library's extension, so the library is refused whole, as every other check
    # refuses it, and the scheme stays free.
    mcp = QuickMCP("t")
    server = mcp.server

    async def handler(ctx, params):
        return {"resources": []}

    server._mcp_server.add_request_handler(DIRECTORY_READ, ExtensionParams, handler)
    before = (
        list(server._extensions),
        list(server.middleware),
        list(server.providers),
    )
    cannot = r"library .*Box is not added: resources/directory/read cannot be bound: "
    with pytest.raises(LibraryError, match=cannot):
        mcp.add_library(Box())
    assert mcp.libraries == ()
    assert (
        list(server._extensions),
        list(server.middleware),
        list(server.providers),
    ) == before
    with pytest.raises(LibraryError, match=cannot):
        mcp.add_library(Box())
    mcp.resource("box://x")(lambda: "x")


@pytest.mark.parametrize("order", ["plugin first", "library first"])
async def test_folders_answer_with_a_plugin_in_either_order(tmp_path, order):
    mcp = QuickMCP("t", config={})
    if order == "plugin first":
        mcp.add_plugin(copy(tmp_path), namespace=None)
        mcp.add_library(Box())
    else:
        mcp.add_library(Box())
        mcp.add_plugin(copy(tmp_path), namespace=None)
    server = mcp.server
    assert len(holders(server)) == 1
    assert count(server, ReadTheIndex) == 1
    async with Client(server) as client:
        for uri in ("prompt://t", "box://inbox"):
            page = await read_directory(client, uri=uri)
            assert page["resources"]
        assert await read(client, "box://inbox") == INBOX_INDEX
        with pytest.raises(MCPError) as caught:
            await read_directory(client, uri="box://nowhere")
        assert caught.value.error.message == "Directory not found"
        folders = [
            r["uri"]
            for r in (await read_directory(client, uri="prompt://t"))["resources"]
            if r.get("mimeType") == "inode/directory"
        ]
        for folder in folders[:1]:
            assert await read(client, folder) == await read(
                client, f"{folder}/_index.md"
            )


async def test_a_library_added_while_serving_warns_that_directory_read_is_unbound(
    caplog,
):
    mcp = QuickMCP("t")
    caplog.set_level(logging.WARNING, logger="kubed.mcp.resources")
    async with Client(mcp.server) as client:
        advertisers = count(mcp.server, AdvertiseLegacyExtensions)
        mcp.add_library(Box())
        assert count(mcp.server, AdvertiseLegacyExtensions) == advertisers
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        text = warnings[0].getMessage()
        assert "resources/directory/read is not bound for library" in text
        assert "it was added after serving started" in text
        assert "box://inbox/a" in await read(client, "box://inbox/_index.md")
        with pytest.raises(MCPError) as caught:
            await read_directory(client, uri="box://inbox")
        assert caught.value.error.code == -32601
        assert await read(client, "box://inbox") == INBOX_INDEX
    assert FOLDERS not in mcp.server._extensions
    assert holders(mcp.server) == []


async def test_a_library_added_while_serving_with_a_plugin_does_not_warn(
    tmp_path, caplog
):
    mcp = QuickMCP("t", config={})
    mcp.add_plugin(copy(tmp_path), namespace=None)
    caplog.set_level(logging.WARNING, logger="kubed.mcp.resources")
    async with Client(mcp.server) as client:
        mcp.add_library(Box())
        assert [r for r in caplog.records if r.levelno == logging.WARNING] == []
        page = await read_directory(client, uri="box://inbox")
        assert page["resources"]
        assert await read(client, "box://inbox") == INBOX_INDEX


# ---- an undescribed node and a malformed entry ----


async def test_an_index_of_undescribed_nodes_reads():
    notes = Notes()
    async with Client(served(notes).server) as client:
        text = await read(client, "notes://notes/_index.md")
        assert "notes://notes/{note_id}" in text
        result = await client.call_tool(
            "read_resource", {"uri": "notes://notes/_index.md"}, raise_on_error=False
        )
        assert not result.is_error
        assert "notes://notes/{note_id}" in result.content[0].text
        assert "NoneType" not in result.content[0].text
        rows = json.loads(await read(client, "notes://notes/_index.json"))
        assert [r["uri"] for r in rows] == ["notes://notes/_next"]


async def test_a_malformed_entry_is_masked_on_every_road(caplog):
    box = Box()
    box.listing = [Entry("inbox/a", name=5)]
    caplog.set_level(logging.ERROR, logger="kubed.mcp.resources")
    async with Client(served(box).server) as client:
        for uri in ("box://inbox/_index.md", "box://inbox"):
            with pytest.raises(MCPError) as caught:
                await client.read_resource(uri)
            assert caught.value.error.code == -32603
            assert caught.value.error.message == "Internal server error"
            assert "validation" not in str(caught.value)
        with pytest.raises(MCPError) as caught:
            await read_directory(client, uri="box://inbox")
        assert caught.value.error.message == "Internal server error"
        assert "validation" not in str(caught.value)
        for uri in ("box://inbox", "box://inbox/_index.md"):
            result = await client.call_tool(
                "read_resource", {"uri": uri}, raise_on_error=False
            )
            assert result.is_error
            assert "Internal server error" in result.content[0].text
            assert "validation" not in result.content[0].text
    assert [r for r in caplog.records if r.levelno == logging.ERROR]
