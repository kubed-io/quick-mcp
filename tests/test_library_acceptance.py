"""A library written against the public interface only (RES-3), served end to end.

It is neutral on purpose: ``notes://`` holds shelves, entries and a queue, each answered
for the caller's own headers. The queue is kubed-mcp's own ``Inbox``.
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from fastmcp import Client
from gateway_server import over_http
from mcp.shared.exceptions import MCPError
from skill_server import read_directory

from kubed.mcp import QuickMCP
from kubed.mcp._libraries import _LIBRARIES
from kubed.mcp.queue import Inbox
from kubed.mcp.resources import (
    Caller,
    Entry,
    Library,
    NotFound,
    collection,
    item,
    resource_link,
    special,
)

pytestmark = pytest.mark.unit

# ---- the library: nothing here is FastMCP's -----------------------------------------
# LIBRARY-BEGIN


def owner(caller: Caller) -> str:
    found = caller.headers.get("x-owner")
    if not found:
        raise NotFound("owner")
    return found[0]


def reader(caller: Caller) -> tuple[str, str]:
    found = caller.headers.get("x-reader")
    if not found:
        raise NotFound("reader")
    return owner(caller), found[0]


def selection(caller: Caller) -> set[str] | None:
    found = caller.headers.get("x-shelves")
    if not found:
        return None
    return {name.strip() for each in found for name in each.split(",")}


class Notes(Library):
    """Shelves, entries and the caller's queue."""

    scheme = "notes"

    def __init__(self, catalog: Catalog, queue: Inbox) -> None:
        self.catalog, self.queue = catalog, queue

    @collection("shelves", description="The shelves this caller can see.")
    async def shelves(self, caller: Caller) -> list[Entry]:
        return [
            Entry(f"shelves/{s.group}/{s.name}", s.name, s.summary)
            for s in await self.catalog.shelves(owner(caller), selection(caller))
        ]

    @item("shelves/{group}/{name}", description="A shelf's sheet.")
    async def sheet(self, caller: Caller, group: str, name: str):
        return await self.catalog.sheet(owner(caller), selection(caller), group, name)

    @item("entries/{entry_id}", description="One of the caller's entries.")
    async def entry(self, caller: Caller, entry_id: str):
        return await self.catalog.entry(owner(caller), entry_id)

    @collection("queue", description="The caller's queue, read-only.")
    async def waiting(self, caller: Caller) -> list[Entry]:
        box, _ = reader(caller)
        return [
            Entry(f"queue/{ident}", ident, text)
            for ident, text in await self.queue.peek(box, 50)
        ]

    @item("queue/{note_id}", description="One note.")
    async def note(self, caller: Caller, note_id: str):
        box, _ = reader(caller)
        for ident, text in await self.queue.peek(box, 50):
            if ident == note_id:
                return text
        return None

    @special(
        "queue/_next",
        description="Acknowledges what you last read, then gives the next note.",
        listed=False,
    )
    async def cursor(self, caller: Caller):
        box, who = reader(caller)
        await self.queue.ack(box, await self.queue.pending(box, who))
        taken = await self.queue.take(box, reader=who, count=1)
        return taken[0][1] if taken else None


# LIBRARY-END
# ---- the test's own: an invented catalog --------------------------------------------


@dataclass
class Shelf:
    group: str
    name: str
    summary: str


@dataclass
class Catalog:
    shelf_list: list[Shelf] = field(
        default_factory=lambda: [
            Shelf("ns", "alpha", "first"),
            Shelf("ns", "beta", "second"),
        ]
    )
    entries: dict[tuple[str, str], str] = field(
        default_factory=lambda: {
            ("red", "t1"): "red entry",
            ("blue", "t2"): "blue entry",
        }
    )

    async def shelves(self, who, chosen):
        return [s for s in self.shelf_list if chosen is None or s.name in chosen]

    async def sheet(self, who, chosen, group, name):
        for s in await self.shelves(who, chosen):
            if (s.group, s.name) == (group, name):
                return {"name": s.name, "owner": who}
        return None

    async def entry(self, who, entry_id):
        return self.entries.get((who, entry_id))


RED = {"X-Owner": "red", "X-Reader": "r1"}


@pytest.fixture
async def served(inbox):
    ids = [await inbox.send("red", text) for text in ("hello", "again")]
    mcp = QuickMCP("t")
    mcp._container.provide(Catalog, Catalog())
    mcp._container.provide(Inbox, inbox)
    mcp._libraries._register(Notes, "test")  # built by the container, by annotation
    return inbox, mcp, ids


async def read(client: Client, uri: str):
    return (await client.read_resource(uri))[0].text


def test_the_library_uses_only_the_interface():
    source = Path(__file__).read_text()
    body = source.split("# LIBRARY-BEGIN")[1].split("# LIBRARY-END")[0]
    used = {n.id for n in ast.walk(ast.parse(body)) if isinstance(n, ast.Name)}
    interface = {
        alias.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module == "kubed.mcp.resources"
        for alias in node.names
    }
    assert {
        "Caller",
        "Entry",
        "Library",
        "NotFound",
        "collection",
        "item",
        "special",
    } <= (used & interface)
    assert "fastmcp" not in body.lower()


async def test_an_item_is_read_for_its_owner(served):
    _, mcp, _ = served
    async with over_http(mcp, headers=RED) as client:
        assert await read(client, "notes://entries/t1") == "red entry"
        assert "alpha" in await read(client, "notes://shelves/ns/alpha")


async def test_an_entry_of_another_owner_is_a_miss(served):
    _, mcp, _ = served
    async with over_http(mcp, headers=RED) as client:
        with pytest.raises(MCPError, match="Resource not found"):
            await client.read_resource("notes://entries/t2")


async def test_a_caller_with_no_owner_or_reader_is_a_miss(served):
    _, mcp, _ = served
    async with over_http(mcp, headers={"X-Owner": "red"}) as client:
        for uri in ("notes://queue/a", "notes://queue/_next"):
            with pytest.raises(MCPError, match="Resource not found"):
                await client.read_resource(uri)
    async with over_http(mcp) as client:
        with pytest.raises(MCPError, match="Resource not found"):
            await client.read_resource("notes://entries/t1")


async def test_next_moves_along_the_queue_each_read(served):
    inbox, mcp, ids = served
    async with over_http(mcp, headers=RED) as client:
        assert await read(client, "notes://queue/_next") == "hello"
        assert await inbox.pending("red", "r1") == [ids[0]]
        assert await read(client, "notes://queue/_next") == "again"
        # the first read was acknowledged by the second: one note is left, held by r1
        assert await inbox.size("red") == 1
        assert await inbox.pending("red", "r1") == [ids[1]]


async def test_a_note_is_read_by_its_reader(served):
    _, mcp, ids = served
    async with over_http(mcp, headers=RED) as client:
        assert await read(client, f"notes://queue/{ids[1]}") == "again"
        with pytest.raises(MCPError, match="Resource not found"):
            await client.read_resource("notes://queue/zzz")


async def test_a_shelf_outside_the_selection_is_a_miss(served):
    _, mcp, _ = served
    sent = {**RED, "X-Shelves": "alpha"}
    async with over_http(mcp, headers=sent) as client:
        assert "alpha" in await read(client, "notes://shelves/ns/alpha")
        with pytest.raises(MCPError, match="Resource not found"):
            await client.read_resource("notes://shelves/ns/beta")


async def test_a_collection_is_listed_by_its_hook_for_the_request(served):
    _, mcp, ids = served
    libraries = _LIBRARIES[mcp.server]

    @mcp.tool
    async def listing(uri: str) -> list[str]:
        return [e.path for e in await libraries.entries(uri)]

    async with over_http(mcp, headers={**RED, "X-Shelves": "beta"}) as client:
        got = await client.call_tool("listing", {"uri": "notes://shelves"})
        assert got.data == ["shelves/ns/beta"]
        got = await client.call_tool("listing", {"uri": "notes://queue"})
        assert got.data == [f"queue/{ids[0]}", f"queue/{ids[1]}"]
    async with over_http(mcp, headers={"X-Owner": "red"}) as client:
        got = await client.call_tool(
            "listing", {"uri": "notes://queue"}, raise_on_error=False
        )
        assert got.is_error  # no reader: NotFound is the hook's, not a list


async def test_a_value_comes_from_the_query_too(served):
    _, mcp, _ = served

    class Q(Library):
        scheme = "q"

        @item("echo")
        def echo(self, caller):
            return caller.query["v"][0]

    mcp.add_library(Q())
    async with over_http(mcp, params={"v": "from-query"}) as client:
        assert await read(client, "q://echo") == "from-query"


async def test_only_the_collections_are_listed(served):
    # The templates are listed beside them (RES-9).
    _, mcp, _ = served
    async with over_http(mcp, headers=RED) as client:
        rows = await client.list_resources()
        assert [(r.uri, r.mime_type) for r in rows] == [
            ("notes://shelves", "inode/directory"),
            ("notes://queue", "inode/directory"),
        ]
        templates = await client.list_resource_templates()
        assert [t.uri_template for t in templates] == [
            "notes://shelves/{group}/{name}",
            "notes://entries/{entry_id}",
            "notes://queue/{note_id}",
        ]


async def test_the_shelves_are_a_folder(served):
    _, mcp, _ = served
    async with over_http(mcp, headers=RED) as client:
        assert await read(client, "notes://shelves/_index.md") == (
            "notes://shelves/ns/alpha: first\n"
            "notes://shelves/ns/beta: second\n"
            "notes://shelves/{group}/{name}: A shelf's sheet.\n"
        )
        with pytest.raises(MCPError, match=r"notes://shelves/_index\.md"):
            await client.read_resource("notes://shelves")
        page = await read_directory(client, uri="notes://shelves")
        assert [r["uri"] for r in page["resources"]] == [
            "notes://shelves/ns/alpha",
            "notes://shelves/ns/beta",
        ]
    async with over_http(mcp, headers={**RED, "X-Shelves": "beta"}) as client:
        assert await read(client, "notes://shelves/_index.md") == (
            "notes://shelves/ns/beta: second\n"
            "notes://shelves/{group}/{name}: A shelf's sheet.\n"
        )


async def test_the_queue_is_a_folder_without_its_cursor(served):
    inbox, mcp, ids = served
    a, b = ids
    async with over_http(mcp, headers=RED) as client:
        index = await read(client, "notes://queue/_index.md")
        assert index == (
            f"notes://queue/{a}: hello\n"
            f"notes://queue/{b}: again\n"
            "notes://queue/{note_id}: One note.\n"
        )
        assert "_next" not in index
        rows = json.loads(await read(client, "notes://queue/_index.json"))
        assert [(r["uri"], r["name"], r["description"]) for r in rows] == [
            (f"notes://queue/{a}", a, "hello"),
            (f"notes://queue/{b}", b, "again"),
        ]
        with pytest.raises(MCPError, match=r"notes://queue/_index\.md"):
            await client.read_resource("notes://queue")
        page = await read_directory(client, uri="notes://queue")
        assert [(r["uri"], r["name"], r["description"]) for r in page["resources"]] == [
            (f"notes://queue/{a}", a, "hello"),
            (f"notes://queue/{b}", b, "again"),
        ]
        assert await inbox.pending("red", "r1") == []  # listing took nothing
        assert await read(client, "notes://queue/_next") == "hello"


async def test_a_caller_with_no_reader_has_no_queue_folder(served):
    _, mcp, _ = served
    async with over_http(mcp, headers={"X-Owner": "red"}) as client:
        for uri in ("notes://queue/_index.md", "notes://queue"):
            with pytest.raises(MCPError) as error:
                await client.read_resource(uri)
            assert "Resource not found" in str(error.value)
            assert "is a folder" not in str(error.value)
        with pytest.raises(MCPError, match="Directory not found"):
            await read_directory(client, uri="notes://queue")


async def test_the_library_behind_a_gateway(served):
    _, mcp, ids = served
    a, b = ids

    @mcp.tool
    def send_note() -> list:
        """Send."""
        return resource_link("notes://entries/t1")

    async with over_http(mcp, header="kb+", headers=RED) as client:
        index = await read(client, "kb+notes://queue/_index.md")
        assert index == (
            f"kb+notes://queue/{a}: hello\n"
            f"kb+notes://queue/{b}: again\n"
            "kb+notes://queue/{note_id}: One note.\n"
        )
        assert await read(client, "kb+notes://queue/_next") == "hello"
        link, _ = (await client.call_tool("send_note", {})).content
        assert str(link.uri) == "kb+notes://entries/t1"


async def test_the_library_lists_and_completes_for_its_caller(served):
    from test_library_delivery import complete

    inbox, mcp, ids = served
    sent = {**RED, "X-Shelves": "alpha"}
    async with over_http(mcp, headers=sent) as client:
        rows = await client.list_resources()
        templates = await client.list_resource_templates()
        assert [(r.uri, r.mime_type) for r in rows] == [
            ("notes://shelves", "inode/directory"),
            ("notes://queue", "inode/directory"),
        ]
        assert [t.uri_template for t in templates] == [
            "notes://shelves/{group}/{name}",
            "notes://entries/{entry_id}",
            "notes://queue/{note_id}",
        ]
        assert not [r for r in rows if "_next" in str(r.uri)]
        assert not [t for t in templates if "_next" in t.uri_template]
        shelf = "notes://shelves/{group}/{name}"
        got = await complete(client, shelf, "name", "", {"group": "ns"})
        assert got.values == ["alpha"]
        assert (await complete(client, shelf, "group")).values == ["ns"]
        entry = "notes://entries/{entry_id}"
        assert (await complete(client, entry, "entry_id")).values == []
        queue = "notes://queue/{note_id}"
        for _ in range(2):
            assert (await complete(client, queue, "note_id")).values == ids
    assert await inbox.pending("red", "r1") == []  # completion took nothing
    assert await inbox.size("red") == 2
    async with over_http(mcp) as client:
        got = await complete(
            client, "notes://shelves/{group}/{name}", "name", "", {"group": "ns"}
        )
        assert got.values == []
