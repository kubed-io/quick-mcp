"""Serving a library's items and specials, beside a plugin, and the two tools (RES-3, RES-7)."""

from __future__ import annotations

import json
import logging

import pytest
from fastmcp import Client
from fastmcp.server.middleware import Middleware
from gateway_server import over_http
from library_server import Notes, served
from mcp.shared.exceptions import MCPError
from plugin_server import ENTRY, copy
from skill_server import BOTH, request

from kubed.mcp import QuickMCP
from kubed.mcp._libraries import _LIBRARIES
from kubed.mcp.resources import Entry, Library, NotFound, collection, item, special

pytestmark = pytest.mark.unit

OFF = {"X-MCP-Resources": "off"}


def miss(uri: str) -> str:
    return f"Resource not found: '{uri}'"


async def read(client: Client, uri: str):
    return (await client.read_resource(uri))[0]


class Kinds(Library):
    scheme = "kinds"

    @item("kinds/dict")
    def a_dict(self, caller):
        return {"a": 1}

    @item("kinds/text")
    def text(self, caller):
        return "plain"

    @item("kinds/bytes")
    def blob(self, caller):
        return b"\x00\x01"

    @item("kinds/md", mime_type="text/markdown")
    def md(self, caller):
        return "# h"

    @item("kinds/async")
    async def later(self, caller):
        return "later"


# ---- items and specials -------------------------------------------------------------


async def test_an_item_is_read_by_its_address():
    notes = Notes()
    async with Client(served(notes).server) as client:
        got = await read(client, "notes://notes/7")
    assert got.text == "note 7"
    assert notes.calls == [("note", "7")]


async def test_content_kinds_and_a_declared_mime_type():
    async with Client(served(Kinds()).server) as client:
        a_dict = await read(client, "kinds://kinds/dict")
        text = await read(client, "kinds://kinds/text")
        blob = await read(client, "kinds://kinds/bytes")
        md = await read(client, "kinds://kinds/md")
        later = await read(client, "kinds://kinds/async")
    assert json.loads(a_dict.text) == {"a": 1}
    assert a_dict.mimeType == "application/json"
    assert (text.text, text.mimeType) == ("plain", "text/plain")
    assert blob.blob and blob.mimeType == "application/octet-stream"
    assert (md.text, md.mimeType) == ("# h", "text/markdown")
    assert later.text == "later"


async def test_a_special_is_read_and_beats_the_item_template():
    notes = Notes()
    async with Client(served(notes).server) as client:
        assert (await read(client, "notes://notes/_next")).text == "next"
        assert (await read(client, "notes://notes/7")).text == "note 7"
    assert notes.calls == [("next",), ("note", "7")]


class SpecialFirst(Library):
    scheme = "sf"

    @special("a/_x")
    def x(self, caller):
        return "special"

    @item("a/{name}")
    def by_name(self, caller, name):
        return f"item {name}"


class ItemFirst(Library):
    scheme = "itf"

    @item("a/{name}")
    def by_name(self, caller, name):
        return f"item {name}"

    @special("a/_x")
    def x(self, caller):
        return "special"


@pytest.mark.parametrize(("lib", "uri"), [(SpecialFirst, "sf"), (ItemFirst, "itf")])
async def test_the_special_wins_whichever_was_declared_first(lib, uri):
    async with Client(served(lib()).server) as client:
        assert (await read(client, f"{uri}://a/_x")).text == "special"
        assert (await read(client, f"{uri}://a/y")).text == "item y"


class Inbox(Library):
    scheme = "x"

    def __init__(self):
        self.items: list[tuple[str, str]] = []

    @item("inbox/{box}/{message_id}")
    def message(self, caller, box, message_id):
        self.items.append((box, message_id))
        return f"message {message_id}"

    @special("inbox/{box}/_next")
    def next(self, caller, box):
        return f"next of {box}"


async def test_a_templated_special_beats_an_item_declared_before_it():
    inbox = Inbox()
    async with Client(served(inbox).server) as client:
        assert (await read(client, "x://inbox/a/_next")).text == "next of a"
        assert inbox.items == []
        assert (await read(client, "x://inbox/a/m1")).text == "message m1"
    assert inbox.items == [("a", "m1")]


class Once(Library):
    scheme = "once"

    def __init__(self):
        self.count = 0

    @special("box/_next")
    def nxt(self, caller):
        self.count += 1
        return f"n{self.count}"


class Count(Middleware):
    def __init__(self):
        self.reads = 0

    async def on_read_resource(self, context, call_next):
        self.reads += 1
        return await call_next(context)


@pytest.mark.parametrize("middleware", [False, True])
async def test_the_hook_runs_once_per_read(middleware):
    once = Once()
    mcp = served(once)
    if middleware:
        mcp.server.add_middleware(Count())
    async with Client(mcp.server) as client:
        assert (await read(client, "once://box/_next")).text == "n1"
        assert once.count == 1
        result = await client.call_tool("read_resource", {"uri": "once://box/_next"})
        assert result.content[0].text == "n2"
        assert once.count == 2


async def test_a_lookup_runs_no_hook():
    notes = Notes()
    mcp = served(notes)
    got = await mcp.server.get_resource("notes://notes/_next")
    template = await mcp.server.get_resource_template("notes://notes/7")
    assert got is not None and template is not None
    assert notes.calls == []


@pytest.mark.parametrize("note", ["none", "lost"])
async def test_not_found_is_a_miss(note):
    uri = f"notes://notes/{note}"
    async with Client(served(Notes()).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource(uri)
    assert caught.value.error.code == -32602
    assert caught.value.error.message == miss(uri)
    assert caught.value.error.data == {"uri": uri}


@pytest.mark.parametrize("note", ["none", "lost"])
async def test_a_library_miss_logs_nothing_above_debug(note, caplog):
    uri = f"notes://notes/{note}"
    caplog.set_level(logging.DEBUG)
    async with Client(served(Notes()).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource(uri)
        assert caught.value.error.code == -32602
        assert caught.value.error.message == miss(uri)
        assert caught.value.error.data == {"uri": uri}
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
        caplog.clear()
        result = await client.call_tool(
            "read_resource", {"uri": uri}, raise_on_error=False
        )
        assert result.is_error
        assert result.content[0].text == miss(uri)
    assert [r for r in caplog.records if r.levelno > logging.INFO] == []


async def test_an_address_no_node_matches_is_a_miss_and_the_tool_says_the_same():
    uri = "notes://elsewhere/1"
    async with Client(served(Notes()).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource(uri)
        for target in (uri, "notes://notes/none", "notes://notes/lost"):
            result = await client.call_tool(
                "read_resource", {"uri": target}, raise_on_error=False
            )
            assert result.is_error
            assert result.content[0].text == miss(target)
    assert caught.value.error.code == -32602
    assert caught.value.error.data == {"uri": uri}


async def test_a_hook_that_raises_is_a_masked_read_error_and_logged(caplog):
    caplog.set_level(logging.ERROR)
    mcp = QuickMCP("t", mask_error_details=True)
    mcp.add_library(Notes())
    async with Client(mcp.server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource("notes://notes/boom")
    assert "secret detail" not in str(caught.value)
    assert any(
        r.exc_info and "secret detail" in str(r.exc_info[1]) for r in caplog.records
    )


# ---- collections -------------------------------------------------------------------


class Tasks(Library):
    scheme = "tasks"

    def __init__(self):
        self.runs = 0
        self.bad = False

    @collection("tasks")
    def tasks(self, caller):
        self.runs += 1
        return ["x"] if self.bad else [Entry("tasks/a", name="a")]


class Sessions(Library):
    scheme = "session"

    @collection("{name}/downloads")
    def downloads(self, caller, name):
        return [Entry(f"{name}/downloads/{name}.txt")]


async def test_a_collections_own_address_is_a_folder_miss():
    async with Client(served(Tasks()).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource("tasks://tasks")
    assert caught.value.error.message == (
        "Resource not found: 'tasks://tasks'. tasks://tasks is a folder: "
        "read tasks://tasks/_index.md to list it."
    )


async def test_entries_is_the_hooks_list_and_is_not_cached():
    tasks = Tasks()
    mcp = served(tasks)
    libraries = _LIBRARIES[mcp.server]
    assert await libraries.entries("tasks://tasks") == [Entry("tasks/a", name="a")]
    assert await libraries.entries("tasks://other") is None
    await libraries.entries("tasks://tasks")
    assert tasks.runs == 2
    tasks.bad = True
    with pytest.raises(TypeError, match="Entry"):
        await libraries.entries("tasks://tasks")


class Quiet(Library):
    scheme = "quiet"

    @collection("none")
    def none(self, caller):
        return None

    @collection("gone")
    def gone(self, caller):
        raise NotFound("gone")


@pytest.mark.parametrize("uri", ["quiet://none", "quiet://gone"])
async def test_a_collection_hook_with_nothing_there_reads_as_not_found(uri):
    mcp = served(Quiet())
    assert await _LIBRARIES[mcp.server].entries(uri) is None


async def test_a_collection_template_gets_its_variables():
    mcp = served(Sessions())
    got = await _LIBRARIES[mcp.server].entries("session://abc/downloads")
    assert got == [Entry("abc/downloads/abc.txt")]


# ---- addresses ---------------------------------------------------------------------


class Files(Library):
    scheme = "files"

    @item("files/{name}")
    def one(self, caller, name):
        return name

    @item("tree/{+path}")
    def tree(self, caller, path):
        return path


async def test_an_upper_case_scheme_reads():
    async with Client(served(Notes()).server) as client:
        assert (await read(client, "NOTES://notes/9")).text == "note 9"


async def test_a_value_that_climbs_is_a_miss():
    # The client's own URL parsing resolves a bare "..", so the miss names that spelling.
    async with Client(served(Notes()).server) as client:
        for uri in (
            "notes://notes/..",
            "notes://notes/%2e%2e",
            "notes://notes/..%2f..",
        ):
            with pytest.raises(MCPError) as caught:
                await client.read_resource(uri)
            assert caught.value.error.code == -32602
            assert caught.value.error.message.startswith("Resource not found: ")


async def test_a_value_with_a_slash_is_a_miss_and_plus_takes_one():
    async with Client(served(Files()).server) as client:
        with pytest.raises(MCPError):
            await client.read_resource("files://files/a/b")
        assert (await read(client, "files://tree/a/b")).text == "a/b"


class Mixed(Library):
    scheme = "mixed"

    @item("m/sync")
    def a(self, caller):
        return "sync"

    @item("m/async/{x}")
    async def b(self, caller, x):
        return f"async {x}"


async def test_the_hook_may_be_sync_or_async():
    async with Client(served(Mixed()).server) as client:
        assert (await read(client, "mixed://m/sync")).text == "sync"
        assert (await read(client, "mixed://m/async/1")).text == "async 1"


async def test_a_library_lists_its_rows_and_templates():
    async with Client(served(Notes()).server) as client:
        rows = await client.list_resources()
        assert [(str(r.uri), r.mime_type) for r in rows] == [
            ("notes://notes", "inode/directory"),
            ("notes://notes/_next", None),
        ]
        templates = await client.list_resource_templates()
        assert [(t.uri_template, t.name) for t in templates] == [
            ("notes://notes/{note_id}", "note")
        ]
    plain = QuickMCP("t")
    assert not any(
        type(p).__name__ == "LibraryProvider" for p in plain.server.providers
    )


class NeedsKey(Library):
    scheme = "needs"

    def __init__(self, missing: Notes):
        self.missing = missing

    @item("n/x")
    def x(self, caller):
        return "x"


async def test_a_library_that_cannot_be_built_fails_its_first_read(caplog):
    caplog.set_level(logging.ERROR)
    mcp = QuickMCP("t")
    mcp._libraries._register(NeedsKey, "test")
    async with Client(mcp.server) as client:
        with pytest.raises(MCPError):
            await client.read_resource("needs://n/x")
    text = " ".join(
        f"{r.getMessage()} {r.exc_info[1] if r.exc_info else ''}"
        for r in caplog.records
        if r.levelno >= logging.ERROR
    )
    assert "NeedsKey" in text and "missing" in text


# ---- RES-7: a plugin and a library --------------------------------------------------


@pytest.mark.parametrize("order", ["plugin first", "library first", "one set"])
async def test_a_plugin_and_a_library_are_both_served(tmp_path, order):
    root = copy(tmp_path)
    mcp = QuickMCP("t", config=BOTH)
    if order == "plugin first":
        mcp.add_plugin(root)
        mcp.add_library(Notes())
    elif order == "library first":
        mcp.add_library(Notes())
        mcp.add_plugin(root)
    else:
        staging = mcp.plugin_set()
        staging.add(root)
        mcp.add_library(Notes())
        mcp.serve(staging)
    async with Client(mcp.server) as client:
        assert "demo-guide" in (await read(client, ENTRY)).text
        assert (await read(client, "prompt://t/greet.md")).text
        assert (await read(client, "notes://notes/7")).text == "note 7"
        skills = await request(client, "skills/list")
    assert [s["uri"] for s in skills["skills"]] == [ENTRY]
    for uri in ("prompt://x", "notes://x"):
        with pytest.raises(ValueError, match="reserved"):
            mcp.resource(uri)


async def test_a_skill_naming_an_item_and_the_item_are_one_address(tmp_path):
    root = copy(
        tmp_path,
        files={
            "skills/demo-guide/references/GUIDE.md": "see notes://notes/7\n",
        },
    )
    mcp = QuickMCP("t")
    mcp.add_plugin(root)
    mcp.add_library(Notes())
    async with Client(mcp.server) as client:
        guide = (await read(client, "skill://t/demo-guide/references/GUIDE.md")).text
        named = guide.split("see ")[1].split()[0]
        assert (await read(client, named)).text == "note 7"


# ---- the two tools -----------------------------------------------------------------


async def test_a_server_with_only_a_library_serves_the_two_tools():
    mcp = served(Notes())
    async with over_http(mcp, headers=OFF) as client:
        names = {tool.name for tool in await client.list_tools()}
        result = await client.call_tool("read_resource", {"uri": "notes://notes/7"})
    assert {"list_resources", "read_resource"} <= names
    assert result.content[0].text == "note 7"
    async with over_http(mcp) as client:
        names = {tool.name for tool in await client.list_tools()}
        result = await client.call_tool("read_resource", {"uri": "notes://notes/8"})
        listed = await client.call_tool("list_resources", {})
    assert not names & {"list_resources", "read_resource"}
    assert result.content[0].text == "note 8"
    assert [r["uri"] for r in json.loads(listed.content[0].text)["resources"]] == [
        "notes://notes",
        "notes://notes/_next",
    ]


WORDING = (
    "a server with a plugin or a library serves {name} itself, over every resource "
    "(DLV-6)"
)


@pytest.mark.parametrize("name", ["list_resources", "read_resource"])
async def test_a_tool_of_that_name_is_refused_once_there_is_a_library(name):
    mcp = served(Notes())

    def own() -> str:
        return "own"

    with pytest.raises(ValueError, match="serves " + name + " itself"):
        mcp.tool(name)(own)
    with pytest.raises(
        ValueError,
        match=WORDING.format(name=name).replace("(", r"\(").replace(")", r"\)"),
    ):
        mcp.tool(name=name)(own)

    # A server whose own tool has the name cannot add the library.
    other = QuickMCP("t")
    other.server.tool(own, name=name)
    with pytest.raises(ValueError) as caught:
        other.add_library(Notes())
    assert str(caught.value) == (
        f"library {Notes.__module__}.Notes is not added: the server has its own tool "
        f"{name}, but {WORDING.format(name=name)}: remove the server's {name} (DLV-7)"
    )
    assert other.libraries == ()


# ---- the caller (RES-3) -------------------------------------------------------------


class Spy(Library):
    """Keeps the caller of each read, and answers with who asked."""

    scheme = "spy"

    def __init__(self) -> None:
        self.callers: list = []

    @item("who/{name}")
    def who(self, caller, name):
        self.callers.append(caller)
        tenant = caller.headers.get("tenant", ("nobody",))[0]
        return f"{tenant}:{name}"

    @special("who/_me")
    def me(self, caller):
        self.callers.append(caller)
        return "me"

    @collection("who")
    def listed(self, caller):
        self.callers.append(caller)
        return [Entry("who/a")]


def spied(**kwargs) -> tuple[Spy, QuickMCP]:
    spy = Spy()
    mcp = QuickMCP("t", **kwargs)
    mcp.add_library(spy)
    return spy, mcp


async def test_the_caller_carries_the_request():
    spy, mcp = spied()
    sent = {"Hotline-Agents": "a, b", "X-Many": "1"}
    async with over_http(mcp, headers=sent, params={"agents": "x"}) as client:
        await read(client, "spy://who/1")
    (caller,) = spy.callers
    assert caller.headers["hotline-agents"] == ("a, b",)
    assert caller.headers["x-many"] == ("1",)
    assert caller.query["agents"] == ("x",)
    assert all(name == name.lower() for name in caller.headers)
    with pytest.raises(TypeError):
        caller.headers["new"] = ("x",)
    with pytest.raises(TypeError):
        caller.query["new"] = ("x",)
    with pytest.raises(AttributeError):
        caller.query = {}


async def test_a_repeated_parameter_keeps_every_value():
    spy, mcp = spied()
    async with over_http(mcp, query="kb%2B&k=1&k=2") as client:
        await read(client, "spy://who/1")
    (caller,) = spy.callers
    assert caller.query["k"] == ("1", "2")


async def test_the_caller_carries_the_delivery_inputs():
    spy, mcp = spied()
    sent = {
        "X-MCP-Resources": "off",
        "X-MCP-Via": "local",
        "X-MCP-Resource-Prefix": "kb+",
    }
    async with over_http(mcp, headers=sent) as client:
        await client.call_tool(
            "read_resource", {"uri": "spy://who/1"}, raise_on_error=False
        )
        await read(client, "spy://who/1")
    caller = spy.callers[-1]
    assert caller.delivery.resources == "off"
    assert caller.delivery.via == "local"
    assert caller.prefix == "kb+" == caller.delivery.prefix


async def test_a_header_prefix_alias_resolves_as_the_delivery_says():
    spy, mcp = spied(header_prefix="Kb")
    async with over_http(mcp, headers={"Kb-Resources": "off"}) as client:
        await read(client, "spy://who/1")
    assert spy.callers[0].delivery.resources == "off"


async def test_the_caller_has_the_client_info():
    from mcp_types import Implementation

    spy, mcp = spied()
    async with over_http(
        mcp, mode="legacy", client_info=Implementation(name="x", version="1")
    ) as client:
        await read(client, "spy://who/1")
    assert spy.callers[0].client_info.name == "x"


async def test_without_a_client_info_it_is_none_or_fastmcps_own():
    spy, mcp = spied()
    async with Client(mcp.server) as client:
        await read(client, "spy://who/1")
    info = spy.callers[0].client_info
    assert info is None or info.name


async def test_two_requests_resolved_differently_see_different_reads():
    _, mcp = spied()
    async with (
        over_http(mcp, headers={"Tenant": "red"}) as red,
        over_http(mcp, headers={"Tenant": "blue"}) as blue,
    ):
        assert (await read(red, "spy://who/1")).text == "red:1"
        assert (await read(blue, "spy://who/1")).text == "blue:1"
        assert (await read(red, "spy://who/1")).text == "red:1"


async def test_on_stdio_style_in_memory_the_caller_is_empty():
    spy, mcp = spied()
    async with Client(mcp.server) as client:
        await read(client, "spy://who/1")
        await read(client, "spy://who/_me")
    assert len(spy.callers) == 2
    for caller in spy.callers:
        assert dict(caller.headers) == {} and dict(caller.query) == {}
        assert caller.prefix is None
        assert caller.delivery.resources == "on"


async def test_a_caller_is_given_to_entries_too():
    spy, mcp = spied()
    async with Client(mcp.server):
        listed = await _LIBRARIES[mcp.server].entries("spy://who")
    assert [e.path for e in listed] == ["who/a"]
    assert spy.callers[0] is not None and dict(spy.callers[0].headers) == {}


@pytest.mark.parametrize("uri", ["spy://who/1", "spy://who/_me"])
async def test_one_read_resolves_the_caller_once(monkeypatch, uri):
    from kubed.mcp import _libraries

    _, mcp = spied()
    made = []
    real = _libraries._caller

    def counting():
        made.append(1)
        return real()

    monkeypatch.setattr(_libraries, "_caller", counting)
    async with Client(mcp.server) as client:
        await read(client, uri)
    assert len(made) == 1


def test_a_repeated_header_keeps_both_values():
    from types import SimpleNamespace

    from starlette.requests import Request

    from kubed.mcp import _libraries

    scope = {
        "type": "http",
        "app": SimpleNamespace(state=SimpleNamespace()),
        "query_string": b"k=1",
        "headers": [(b"Hotline-Agents", b"a"), (b"hotline-agents", b"b")],
    }
    request = Request(scope)
    from fastmcp.server import http as fhttp

    token = fhttp._current_http_request.set(request)
    try:
        caller = _libraries._caller()
    finally:
        fhttp._current_http_request.reset(token)
    assert caller.headers["hotline-agents"] == ("a", "b")
