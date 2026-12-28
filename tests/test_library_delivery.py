"""A library's rows in the listings a client reads (RES-9, RES-10, DLV-6, DLV-8)."""

from __future__ import annotations

import json
import logging

import mcp_types
import pytest
from fastmcp import Client
from gateway_server import kit, over_http
from mcp.shared.exceptions import MCPError

from kubed.mcp import QuickMCP
from kubed.mcp.resources import Entry, Library, collection, item, special

pytestmark = pytest.mark.unit

OFF = {"X-MCP-Resources": "off"}


class Mail(Library):
    """The mail.

    Read it all.
    """

    scheme = "mail"

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.raising: Exception | None = None

    @collection("inbox", description="The mail.")
    def inbox(self, caller):
        self.calls.append(("inbox",))
        if self.raising is not None:
            raise self.raising
        return [
            Entry("inbox/a", "a"),
            Entry("inbox/b"),
            Entry("inbox/_count"),
            Entry("inbox/_next"),
            Entry("inbox/a"),
        ]

    @item(
        "inbox/{message_id}", description="One message.", mime_type="application/json"
    )
    def message(self, caller, message_id):
        self.calls.append(("message", message_id))
        return None if message_id == "zz" else {"id": message_id}

    @special("inbox/_count", description="How many.")
    def count(self, caller):
        self.calls.append(("count",))
        return "2"

    @special("inbox/_next", description="Takes the next one.", listed=False)
    def cursor(self, caller):
        self.calls.append(("cursor",))

    @collection("{owner}/files", description="An owner's files.")
    def files(self, caller, owner):
        self.calls.append(("files", owner))
        if owner != "alice":
            return None
        return [Entry("alice/files/a.md"), Entry("alice/files/docs/b.md")]

    @item("{owner}/files/{+path}", description="A file.")
    def file(self, caller, owner, path):
        self.calls.append(("file", owner, path))
        return path

    @special("{owner}/_next", listed=False)
    def owner_next(self, caller, owner):
        self.calls.append(("owner_next", owner))
        return owner

    @special("_status", description="The status.")
    def status(self, caller):
        self.calls.append(("status",))
        return "ok"

    @item("schema", description="The schema.", mime_type="application/schema+json")
    def schema(self, caller):
        self.calls.append(("schema",))
        return {}


class Post(Library):
    scheme = "post"

    @collection("box")
    def box(self, caller):
        return [Entry("box/1")]

    @item("box/{n}")
    def letter(self, caller, n):
        return n


def mailed(*more: Library) -> tuple[Mail, QuickMCP]:
    mcp = QuickMCP("t")
    mail = mcp.add_library(Mail())
    for library in more:
        mcp.add_library(library)
    return mail, mcp


def wire(rows) -> list[dict]:
    """Resources and templates as the wire has them, less their ``_meta``."""
    out = []
    for row in rows:
        dumped = row.model_dump(mode="json", by_alias=True, exclude_none=True)
        dumped.pop("_meta", None)
        out.append(dumped)
    return out


MAIL_ROWS = [
    {
        "uri": "mail://inbox",
        "name": "inbox",
        "description": "The mail.",
        "mimeType": "inode/directory",
    },
    {"uri": "mail://inbox/_count", "name": "count", "description": "How many."},
    {"uri": "mail://_status", "name": "status", "description": "The status."},
    {
        "uri": "mail://schema",
        "name": "schema",
        "description": "The schema.",
        "mimeType": "application/schema+json",
    },
]
POST_ROWS = [{"uri": "post://box", "name": "box", "mimeType": "inode/directory"}]


async def test_resources_list_shows_collections_listed_specials_and_fixed_items():
    _, mcp = mailed(Post())
    async with Client(mcp.server) as client:
        got = wire(await client.list_resources())
    assert got == MAIL_ROWS + POST_ROWS


async def test_listing_runs_no_hook():
    mail, mcp = mailed()
    async with over_http(mcp, headers=OFF) as client:
        await client.list_resources()
        await client.list_resource_templates()
        await client.call_tool("list_resources", {})
    assert mail.calls == []


@pytest.mark.parametrize(
    "headers",
    [
        {"X-MCP-Listed": "none"},
        {"X-MCP-Via": "local"},
        {"X-MCP-Via": "extension"},
        {"X-MCP-Max": "1"},
    ],
)
async def test_the_delivery_inputs_do_not_apply_to_a_library(headers):
    _, mcp = mailed(Post())
    async with over_http(mcp, headers=headers) as client:
        rows = wire(await client.list_resources())
    ours = [r for r in rows if r["uri"].startswith(("mail://", "post://"))]
    assert ours == MAIL_ROWS + POST_ROWS


async def test_the_cap_never_counts_a_library_row(tmp_path):
    mcp = kit(tmp_path)
    mcp.add_library(Mail())
    async with over_http(mcp, headers={"X-MCP-Max": "1"}) as client:
        uris = [r["uri"] for r in wire(await client.list_resources())]
    assert uris == ["skill://lib/guide/SKILL.md"] + [r["uri"] for r in MAIL_ROWS]


@pytest.mark.parametrize("prefix", [None, "kb+"])
async def test_list_resources_lists_the_library_rows(prefix):
    _, mcp = mailed()
    lead = prefix or ""
    async with over_http(mcp, header=prefix, headers=OFF) as client:
        names = [tool.name for tool in await client.list_tools()]
        got = await client.call_tool("list_resources", {})
        plain = wire(await client.list_resources())
    assert "list_resources" in names
    rows = json.loads(got.content[0].text)["resources"]
    assert [r["uri"] for r in rows] == [lead + r["uri"] for r in MAIL_ROWS]
    assert [r["uri"] for r in plain] == [r["uri"] for r in MAIL_ROWS]


async def test_every_row_reads_as_its_kind():
    _, mcp = mailed()
    async with over_http(mcp, headers=OFF) as client:
        count = await client.call_tool("read_resource", {"uri": "mail://inbox/_count"})
        schema = await client.call_tool("read_resource", {"uri": "mail://schema"})
        folder = await client.call_tool("read_resource", {"uri": "mail://inbox"})
        index = await client.read_resource("mail://inbox/_index.md")
    assert count.content[0].text == "2"
    assert json.loads(schema.content[0].text) == {}
    assert folder.content[0].text == index[0].text
    assert folder.content[0].text.startswith("mail://inbox/")


async def test_a_server_with_no_library_lists_as_before(tmp_path):
    mcp = kit(tmp_path)
    async with Client(mcp.server) as client:
        uris = [r["uri"] for r in wire(await client.list_resources())]
    assert uris == ["skill://lib/guide/SKILL.md"]


MAIL_TEMPLATES = [
    {
        "uriTemplate": "mail://inbox/{message_id}",
        "name": "message",
        "description": "One message.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "mail://{owner}/files",
        "name": "files",
        "description": "An owner's files.",
        "mimeType": "inode/directory",
    },
    {
        "uriTemplate": "mail://{owner}/files/{path*}",
        "name": "file",
        "description": "A file.",
    },
]
POST_TEMPLATES = [{"uriTemplate": "post://box/{n}", "name": "letter"}]


async def test_templates_list_shows_each_listed_node_with_a_variable():
    _, mcp = mailed(Post())
    async with Client(mcp.server) as client:
        got = wire(await client.list_resource_templates())
    assert got == MAIL_TEMPLATES + POST_TEMPLATES


async def test_an_undeclared_media_type_is_not_listed_as_text():
    _, mcp = mailed()
    async with Client(mcp.server) as client:
        rows = wire(await client.list_resources())
        templates = wire(await client.list_resource_templates())
        message = (await client.read_resource("mail://inbox/a"))[0]
        file = (await client.read_resource("mail://alice/files/a.md"))[0]
    count = next(r for r in rows if r["uri"] == "mail://inbox/_count")
    path = next(t for t in templates if t["uriTemplate"].endswith("{path*}"))
    assert "mimeType" not in count
    assert "mimeType" not in path
    assert message.mime_type == "application/json"
    assert file.mime_type == "text/plain"


async def test_every_listed_template_reads():
    _, mcp = mailed()
    async with Client(mcp.server) as client:
        message = await client.read_resource("mail://inbox/a")
        file = await client.read_resource("mail://alice/files/docs/b.md")
        index = await client.read_resource("mail://alice/files/_index.md")
    assert json.loads(message[0].text) == {"id": "a"}
    assert file[0].text == "docs/b.md"
    assert "a.md" in index[0].text


async def test_templates_stay_plain_under_a_prefix():
    _, mcp = mailed(Post())
    async with over_http(mcp, header="kb+", headers=OFF) as client:
        got = wire(await client.list_resource_templates())
    assert got == MAIL_TEMPLATES + POST_TEMPLATES


async def complete(client, uri, name, value="", context=None) -> mcp_types.Completion:
    ref = mcp_types.ResourceTemplateReference(type="ref/resource", uri=uri)
    return await client.complete(ref, {"name": name, "value": value}, context)


INBOX = "mail://inbox/{message_id}"
FILES = "mail://{owner}/files/{path*}"
ALICE = {"owner": "alice"}


@pytest.mark.parametrize(
    ("uri", "name", "value", "context", "values"),
    [
        (INBOX, "message_id", "", None, ["a", "b"]),
        (INBOX, "message_id", "b", None, ["b"]),
        (FILES, "path", "", ALICE, ["a.md", "docs/b.md"]),
        (FILES, "path", "docs", ALICE, ["docs/b.md"]),
        (FILES, "path", "", {"owner": "bob"}, []),
        (FILES, "path", "", None, []),
        (FILES, "owner", "", None, []),
        ("mail://{owner}/files", "owner", "", None, []),
        (INBOX, "nope", "", None, []),
        ("mail://inbox/{nope}", "nope", "", None, []),
        ("mail://{owner}/_next", "owner", "", None, []),
    ],
)
async def test_an_items_values_come_from_its_collection(
    uri, name, value, context, values
):
    _, mcp = mailed()
    async with Client(mcp.server) as client:
        got = await complete(client, uri, name, value, context)
    assert got.values == values


async def test_completion_runs_only_the_collection_hook():
    mail, mcp = mailed()
    async with Client(mcp.server) as client:
        await complete(client, INBOX, "message_id")
        assert mail.calls == [("inbox",)]
        await complete(client, "mail://{owner}/_next", "owner")
    assert ("owner_next", "alice") not in mail.calls
    assert not [c for c in mail.calls if c[0] == "owner_next"]


async def test_completion_is_capped_at_100():
    class Big(Library):
        scheme = "big"

        @collection("rows")
        def rows(self, caller):
            return [Entry(f"rows/{n}") for n in range(150)]

        @item("rows/{n}")
        def row(self, caller, n):
            return n

    mcp = QuickMCP("t")
    mcp.add_library(Big())
    async with Client(mcp.server) as client:
        got = await complete(client, "big://rows/{n}", "n")
    assert len(got.values) == 100
    assert got.total == 150
    assert got.has_more is True


async def test_a_failing_collection_fails_the_completion(caplog):
    mail, mcp = mailed()
    mail.raising = RuntimeError("secret")
    caplog.set_level(logging.DEBUG)
    async with Client(mcp.server) as client:
        with pytest.raises(MCPError) as caught:
            await complete(client, INBOX, "message_id")
    assert caught.value.error.code == -32603
    assert "secret" not in str(caught.value)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "inbox" in errors[0].getMessage()


async def test_completion_is_declared_with_a_library():
    _, mcp = mailed()
    async with over_http(mcp, mode="legacy") as client:
        assert client.session.server_capabilities.completions is not None
    bare = QuickMCP("t")
    async with over_http(bare, mode="legacy") as client:
        with pytest.raises(MCPError) as caught:
            await complete(client, INBOX, "message_id")
    assert caught.value.error.code == -32601


@pytest.mark.parametrize("order", ["before", "after"])
async def test_the_servers_own_completion_keeps_its_references(order):
    def own(ref, argument, context):
        return ["mine"]

    mcp = QuickMCP("t")

    @mcp.resource("own://items/{item_id}")
    def own_item(item_id: str) -> str:
        return item_id

    @mcp.prompt
    def ask(topic: str) -> str:
        return topic

    if order == "before":
        mcp.server.completion(own)
    mcp.add_library(Mail())
    if order == "after":
        mcp.server.completion(own)
    async with Client(mcp.server) as client:
        owned = await complete(client, "own://items/{item_id}", "item_id")
        prompt = await client.complete(
            mcp_types.PromptReference(type="ref/prompt", name="ask"),
            {"name": "topic", "value": ""},
        )
        library = await complete(client, INBOX, "message_id")
    assert owned.values == ["mine"]
    assert prompt.values == ["mine"]
    assert library.values == ["a", "b"]


async def test_another_reference_with_no_own_handler_is_empty():
    _, mcp = mailed()

    @mcp.resource("own://items/{item_id}")
    def own_item(item_id: str) -> str:
        return item_id

    @mcp.prompt
    def ask(topic: str) -> str:
        return topic

    async with Client(mcp.server) as client:
        owned = await complete(client, "own://items/{item_id}", "item_id")
        prompt = await client.complete(
            mcp_types.PromptReference(type="ref/prompt", name="ask"),
            {"name": "topic", "value": ""},
        )
    assert owned.values == []
    assert prompt.values == []


async def test_the_caller_reaches_the_collection_hook():
    class Owned(Library):
        scheme = "tn"

        @collection("rows")
        def rows(self, caller):
            owner = caller.headers.get("x-owner", ("none",))[0]
            return [Entry(f"rows/{owner}-1"), Entry(f"rows/{owner}-2")]

        @item("rows/{n}")
        def row(self, caller, n):
            return n

    mcp = QuickMCP("t")
    mcp.add_library(Owned())
    seen = {}
    for owner in ("red", "blue"):
        async with over_http(mcp, headers={"X-Owner": owner}) as client:
            seen[owner] = (await complete(client, "tn://rows/{n}", "n")).values
    assert seen == {"red": ["red-1", "red-2"], "blue": ["blue-1", "blue-2"]}


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_a_prefixed_reference_completes(mode):
    _, mcp = mailed()
    async with over_http(mcp, header="kb+", mode=mode) as client:
        prefixed = await complete(client, "kb+" + INBOX, "message_id")
        plain = await complete(client, INBOX, "message_id")
        other = await complete(client, "n8n+" + INBOX, "message_id")
    assert prefixed.values == ["a", "b"]
    assert plain.values == ["a", "b"]
    assert other.values == []


async def test_a_library_added_while_connected_completes():
    mcp = QuickMCP("t")
    async with Client(mcp.server) as client:
        mcp.add_library(Mail())
        got = await complete(client, INBOX, "message_id")
    assert got.values == ["a", "b"]


async def test_a_disabled_template_completes_nothing():
    mail, mcp = mailed()
    mcp.server.disable(components={"template"})
    async with Client(mcp.server) as client:
        assert await client.list_resource_templates() == []
        got = await complete(client, INBOX, "message_id")
    assert got.values == []
    assert mail.calls == []


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_an_outer_auth_middleware_empties_a_completion(mode):
    from fastmcp.server.middleware.authorization import AuthMiddleware

    mcp = QuickMCP("t")
    mcp.server.add_middleware(AuthMiddleware(auth=lambda ctx: False))
    mcp.add_library(Mail())
    async with over_http(mcp, mode=mode) as client:
        got = await complete(client, INBOX, "message_id")
    assert got.values == []


async def test_a_transform_reaches_the_templates_as_it_reaches_the_rows():
    from fastmcp.server.transforms import Namespace

    _, mcp = mailed()
    mcp.server.add_transform(Namespace("x"))
    async with Client(mcp.server) as client:
        rows = [str(r.uri) for r in await client.list_resources()]
        templates = [t.uri_template for t in await client.list_resource_templates()]
    assert "mail://x/inbox" in rows
    assert "mail://x/inbox/{message_id}" in templates
    assert "mail://inbox/{message_id}" not in templates


class Roster(Library):
    scheme = "roster"

    @collection("agents")
    def agents(self, caller):
        return [
            Entry("agents/ns/alpha"),
            Entry("agents/other/alpha"),
            Entry("agents/other/beta"),
            Entry("agents/ns/_raw"),
        ]

    @item("agents/{namespace}/{name}")
    def agent(self, caller, namespace, name):
        return name

    @special("agents/{namespace}/_raw", description="Raw.")
    def raw(self, caller, namespace):
        return namespace


ROSTER = "roster://agents/{namespace}/{name}"


async def test_completion_skips_rows_that_disagree_with_the_context():
    mcp = QuickMCP("t")
    mcp.add_library(Roster())
    async with Client(mcp.server) as client:
        ns = await complete(client, ROSTER, "name", "", {"namespace": "ns"})
        other = await complete(client, ROSTER, "name", "", {"namespace": "other"})
    assert ns.values == ["alpha"]
    assert other.values == ["alpha", "beta"]


async def test_completion_returns_a_repeated_value_once():
    mcp = QuickMCP("t")
    mcp.add_library(Roster())
    async with Client(mcp.server) as client:
        got = await complete(client, ROSTER, "name")
    assert got.values == ["alpha", "beta"]


async def test_completion_ignores_rows_of_another_templated_node():
    class Shelf(Library):
        scheme = "shelf"

        @collection("books")
        def books(self, caller):
            return [Entry("books/a"), Entry("books/b/_raw")]

        @item("books/{title}")
        def book(self, caller, title):
            return title

        @special("books/{title}/_raw")
        def raw(self, caller, title):
            return title

    mcp = QuickMCP("t")
    mcp.add_library(Shelf())
    async with Client(mcp.server) as client:
        got = await complete(client, "shelf://books/{title}", "title")
    assert got.values == ["a"]


async def test_an_uppercase_scheme_completes_as_it_reads():
    _, mcp = mailed()
    async with Client(mcp.server) as client:
        read = await client.read_resource("MAIL://inbox/a")
        got = await complete(client, "MAIL://inbox/{message_id}", "message_id")
    assert read
    assert got.values == ["a", "b"]
