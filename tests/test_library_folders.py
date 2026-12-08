"""A collection's address is a folder, and kubed-mcp's names are no item's (RES-2, RES-8)."""

from __future__ import annotations

import json
import logging

import pytest
from fastmcp import Client
from fastmcp.server.middleware import Middleware
from library_server import served
from mcp.shared.exceptions import MCPError

from kubed.mcp._libraries import _LIBRARIES
from kubed.mcp.resources import Entry, Library, NotFound, collection, item, special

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


async def test_a_collections_address_is_never_an_item():
    box = Box()
    async with Client(served(box).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource("box://alice/files")
        assert caught.value.error.code == -32602
        assert caught.value.error.data == {"uri": "box://alice/files"}
        assert box.calls == []
        assert await read(client, "box://alice/other") == "alice other"
        assert await read(client, "box://alice/files/x/y") == "x/y"


@pytest.mark.parametrize("name", ["_index.md", "_index.json", "_manifest"])
async def test_kubed_names_are_never_an_items_value(name):
    box = Box()
    async with Client(served(box).server) as client:
        for uri in (
            f"box://alice/files/x/{name}",
            f"box://alice/{name}",
            "box://inbox/_manifest",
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
    assert await folder("box://inbox") is None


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


async def test_an_index_of_a_raising_hook_is_masked():
    box = Box()
    box.listing = RuntimeError("secret detail")
    async with Client(served(box).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource("box://inbox/_index.md")
    assert caught.value.error.code == -32603
    assert caught.value.error.message == "Internal server error"
    assert "secret detail" not in str(caught.value)
