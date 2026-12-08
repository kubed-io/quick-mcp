"""A collection's address is a folder, and kubed-mcp's names are no item's (RES-2, RES-8)."""

from __future__ import annotations

import pytest
from fastmcp import Client
from library_server import served
from mcp.shared.exceptions import MCPError

from kubed.mcp._libraries import _LIBRARIES
from kubed.mcp.resources import Entry, Library, collection, item, special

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
