"""A server's libraries behind a gateway: the schemes its prefix rule covers (GW-11,
GW-13, RES-13, RES-14)."""

from __future__ import annotations

import pytest
from fastmcp import FastMCP
from gateway_server import over_http

from kubed.mcp import QuickMCP
from kubed.mcp.gateway import SCHEMES, _schemes_of, prefixed, unprefixed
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
