"""A library hook's failure is logged masked (LOG-8, RES-8, RES-24), folder rows and
completions are the collection hook's, never ``on_read_resource``'s (RES-26), and a served
scheme reads in any case (GW-15)."""

from __future__ import annotations

import logging

import mcp_types
import pytest
from gateway_server import over_http
from library_server import served
from mcp.shared.exceptions import MCPError
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS
from skill_server import read_directory, request

from kubed.mcp import QuickMCP
from kubed.mcp.protocol import Middleware
from kubed.mcp.resources import Entry, Library, collection, item, special

pytestmark = pytest.mark.unit

SECRET = "hunter2"
LEAK = f"GET http://grid:{SECRET}@grid.example/x?token={SECRET} failed"


class Leaky(Library):
    """Every hook fails with a URL that carries a password."""

    scheme = "notes"

    @collection("shelf")
    def shelf(self, caller):
        raise RuntimeError(LEAK)

    @item("shelf/{note_id}")
    def note(self, caller, note_id):
        raise RuntimeError(LEAK)

    @special("shelf/_next")
    def next(self, caller):
        raise RuntimeError(LEAK)

    @item("slow/{note_id}", waits="settled")
    def slow(self, caller, note_id):
        return "never read"

    async def settled(self, caller, note_id):
        raise RuntimeError(LEAK)


class Shelf(Library):
    """One shelf, counted: ``listed`` is how often the collection hook ran."""

    scheme = "notes"

    def __init__(self) -> None:
        self.listed = 0

    @collection("shelf")
    def shelf(self, caller):
        self.listed += 1
        return [Entry("shelf/a", "a", "first")]

    @item("shelf/{note_id}")
    def note(self, caller, note_id):
        return None if note_id == "missing" else f"note {note_id}"

    @item("waiting/{note_id}", waits="settled")
    def waiting(self, caller, note_id):
        return f"waited {note_id}"

    def settled(self, caller, note_id):
        return None

    @item("fixed")
    def fixed(self, caller):
        return "fixed"


def _text(record: logging.LogRecord) -> str:
    """Everything a handler could write for ``record``: its message and its traceback."""
    rendered = (
        logging.Formatter().formatException(record.exc_info) if record.exc_info else ""
    )
    return record.getMessage() + (record.exc_text or "") + rendered


async def complete(client, uri, name, value="", context=None) -> mcp_types.Completion:
    ref = mcp_types.ResourceTemplateReference(type="ref/resource", uri=uri)
    return await client.complete(ref, {"name": name, "value": value}, context)


READS = {
    "item": "notes://shelf/a",
    "special": "notes://shelf/_next",
    "wait": "notes://slow/a?wait=1s",
    "index": "notes://shelf/_index.md",
}


async def failed(client, how: str) -> None:
    """Take the path ``how`` names to a failing hook, and see it fail with a clean
    internal error: no password reaches the client either."""
    if how == "tool":
        result = await client.call_tool(
            "read_resource", {"uri": READS["item"]}, raise_on_error=False
        )
        assert result.is_error
        assert result.content[0].text == "Internal server error"
        return
    with pytest.raises(MCPError) as caught:
        if how in READS:
            await client.read_resource(READS[how])
        elif how == "directory":
            await read_directory(client, uri="notes://shelf")
        else:
            await complete(client, "notes://shelf/{note_id}", "note_id")
    assert caught.value.code == INTERNAL_ERROR
    assert caught.value.message == "Internal server error"
    assert SECRET not in repr(caught.value.error)


@pytest.mark.parametrize(
    "how", ["item", "special", "wait", "index", "directory", "completion", "tool"]
)
async def test_no_record_of_a_failed_hook_holds_the_password(caplog, how):
    caplog.set_level(logging.DEBUG)
    async with over_http(served(Leaky())) as client:
        await failed(client, how)
    ours = [
        r
        for r in caplog.records
        if r.name == "kubed.mcp.resources" and r.levelno == logging.ERROR
    ]
    assert ours, "the hook's failure is logged on the library layer's logger"
    assert "***@grid.example" in _text(ours[0])  # masked, not dropped
    for record in caplog.records:
        if record.name.startswith("fastmcp.client"):  # the test's own client
            continue
        assert SECRET not in _text(record), record.name


# ---- RES-26: folder rows and completions never pass on_read_resource ---------------


class Gate(Middleware):
    """Refuses every folder read and completion, as a server that refuses reads must."""

    def __init__(self) -> None:
        self.reads: list[str] = []

    async def on_read_resource(self, context, call_next):
        self.reads.append(str(context.message.uri))
        return await call_next(context)

    async def on_request(self, context, call_next):
        if context.method in ("resources/directory/read", "completion/complete"):
            raise MCPError(code=INVALID_PARAMS, message="refused")
        return await call_next(context)


async def test_folders_and_completions_reach_on_request_and_never_on_read_resource():
    shelf, gate = Shelf(), Gate()
    mcp = QuickMCP("t")
    mcp.server.add_middleware(gate)  # before the first library (RES-12)
    mcp.add_library(shelf)
    async with over_http(mcp) as client:
        with pytest.raises(MCPError, match="refused"):
            await read_directory(client, uri="notes://shelf")
        with pytest.raises(MCPError, match="refused"):
            await complete(client, "notes://shelf/{note_id}", "note_id")
        await client.read_resource("notes://shelf/_index.md")
    assert shelf.listed == 1  # the refusals ran no hook; the index did
    assert gate.reads == ["notes://shelf/_index.md"]


# ---- GW-15: a served scheme reads in any case ---------------------------------------


@pytest.mark.parametrize(
    "sent, text",
    [
        ("NOTES://shelf/a", "note a"),
        ("Notes://shelf/a", "note a"),
        ("NOTES://fixed", "fixed"),
        ("NOTES://shelf/_index.md", "notes://shelf/a: first"),
        ("NOTES://waiting/a?wait=1s", "waited a"),
    ],
)
async def test_a_raw_read_takes_a_library_scheme_in_any_case(sent, text):
    async with over_http(served(Shelf())) as client:
        got = await request(client, "resources/read", uri=sent)
    (content,) = got["contents"]
    assert text in content["text"]
    assert content["uri"] == sent


async def test_the_read_resource_tool_takes_a_scheme_in_any_case():
    async with over_http(served(Shelf())) as client:
        result = await client.call_tool("read_resource", {"uri": "NOTES://shelf/a"})
    assert result.content[0].text == "note a"


async def test_a_prefixed_address_reads_with_its_scheme_in_any_case():
    async with over_http(served(Shelf()), header="kb+") as client:
        got = await request(client, "resources/read", uri="kb+NOTES://shelf/a")
    assert got["contents"][0]["text"] == "note a"
    assert got["contents"][0]["uri"] == "kb+NOTES://shelf/a"


@pytest.mark.parametrize(
    "header, sent, message",
    [
        (None, "NOTES://shelf/missing", "Resource not found: 'NOTES://shelf/missing'"),
        (
            None,
            "NOTES://shelf/a?x=1",
            "Resource not found: 'NOTES://shelf/a?x=1': a library address takes no query",
        ),
        ("kb+", "KB+notes://shelf/a", "KB+notes://shelf/a"),  # another prefix: as sent
    ],
)
async def test_a_miss_names_the_address_as_sent(header, sent, message):
    async with over_http(served(Shelf()), header=header) as client:
        with pytest.raises(MCPError) as caught:
            await request(client, "resources/read", uri=sent)
    assert message in str(caught.value)
    assert "Internal server error" not in str(caught.value)
