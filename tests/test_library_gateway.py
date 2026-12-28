"""A server's libraries behind a gateway: the schemes its prefix rule covers (GW-11,
GW-13, RES-13, RES-14)."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.resources import Resource
from fastmcp.server.providers import Provider
from fastmcp_tasks.client import call_tool_task
from gateway_server import over_http
from mcp_types import ResourceLink, TextContent
from plugin_server import write
from pydantic import ValidationError
from skill_server import request
from test_handshake import MODES

import kubed.mcp.plugins
from kubed.mcp import QuickMCP, gateway
from kubed.mcp.gateway import (
    SCHEMES,
    _current_server,
    _schemes_of,
    _WriteThePrefix,
    prefixed,
    unprefixed,
)
from kubed.mcp.protocol import MCPError
from kubed.mcp.resources import (
    Entry,
    Library,
    NotFound,
    collection,
    item,
    resource_link,
    special,
)
from kubed.mcp.tasks import TasksComponent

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
        if message_id == "moved":
            raise NotFound("moved to mail://inbox/b")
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


async def test_the_current_server_is_found_by_the_context():
    _, mcp = mailed()
    seen: list = []

    @mcp.tool
    def probe() -> str:
        seen.append(_current_server())
        return "ok"

    async with Client(mcp.server) as client:  # in memory: a context, no HTTP request
        await client.call_tool("probe", {})
    assert seen == [mcp.server]


def test_the_current_server_is_found_by_the_request_with_no_context(monkeypatch):
    # Every road a client reaches has a FastMCP context, so the request branch is pinned
    # by taking the context away: only the app a request carries names the server.
    _, mcp = mailed()
    app = SimpleNamespace(state=SimpleNamespace(fastmcp_server=mcp.server))

    def no_context():
        raise RuntimeError("no context")

    monkeypatch.setattr(gateway, "get_context", no_context)
    monkeypatch.setattr(gateway, "get_http_request", lambda: SimpleNamespace(app=app))
    assert _current_server() is mcp.server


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


async def test_a_prefixed_folder_reads_as_its_index_as_sent():
    sent = "kb+mail://inbox"
    _, mcp = mailed()
    async with over_http(mcp, header="kb+") as client:
        folder = await request(client, "resources/read", uri=sent)
        index = await request(client, "resources/read", uri=f"{sent}/_index.md")
        tool = await client.call_tool("read_resource", {"uri": sent})
    (content,) = folder["contents"]
    text = index["contents"][0]["text"]
    assert {k: content[k] for k in ("uri", "mimeType")} == {
        "uri": sent,
        "mimeType": "text/markdown",
    }
    assert content["text"] == text
    assert text.startswith(f"{sent}/")
    assert tool.content[0].text == text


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


# ---- the library layer's own text (RES-13, GW-5, GW-8) -------------------------------


async def _texts(header, uri):
    _, mcp = mailed()
    async with over_http(mcp, header=header) as client:
        got = await request(client, "resources/read", uri=uri)
    return got["contents"]


async def test_an_index_names_prefixed_addresses():
    base = "kb+mail://inbox"
    md, js = (
        await _texts("kb+", f"{base}/_index.md"),
        await _texts("kb+", f"{base}/_index.json"),
    )
    assert md[0]["text"] == (
        "kb+mail://inbox/a: One message.\nkb+mail://inbox/b: One message.\n"
        "kb+mail://inbox/{message_id}: One message.\n"
    )
    assert [r["uri"] for r in json.loads(js[0]["text"])] == [
        "kb+mail://inbox/a",
        "kb+mail://inbox/b",
    ]
    plain = await _texts(None, "mail://inbox/_index.md")
    assert plain[0]["text"].startswith("mail://inbox/a: One message.\n")
    plain = await _texts(None, "mail://inbox/_index.json")
    assert [r["uri"] for r in json.loads(plain[0]["text"])] == [
        "mail://inbox/a",
        "mail://inbox/b",
    ]


async def test_directory_read_rows_stay_plain():
    _, mcp = mailed()
    async with over_http(mcp, header="kb+") as client:
        got = await request(client, "resources/directory/read", uri="kb+mail://inbox")
    assert [r["uri"] for r in got["resources"]] == [
        "mail://inbox/a",
        "mail://inbox/b",
    ]


@pytest.mark.parametrize("sent", ["kb+mail://inbox/a", "mail://inbox/a"])
async def test_a_hooks_text_is_prefixed(sent):
    got = await _texts("kb+", sent)
    assert got[0]["text"] == "message a; next kb+mail://inbox/_next"
    assert got[0]["uri"] == sent
    got = await _texts(None, "mail://inbox/a")
    assert got[0]["text"] == "message a; next mail://inbox/_next"


async def test_a_hook_that_wrote_its_own_prefix_is_not_written_again():
    got = await _texts("kb+", "kb+mail://inbox/own")
    assert got[0]["text"] == "see kb+mail://inbox/_next"


async def test_a_hooks_json_is_written_and_its_bytes_are_not():
    got = await _texts("kb+", "kb+mail://inbox/json")
    assert got[0]["mimeType"] == "application/json"
    assert json.loads(got[0]["text"]) == {"next": "kb+mail://inbox/_next"}
    got = await _texts("kb+", "kb+mail://inbox/bytes")
    assert base64.b64decode(got[0]["blob"]) == b"mail://inbox/_next"


async def test_a_hooks_skill_address_takes_the_skills_form():
    got = await _texts("kb+", "kb+mail://inbox/skill")
    assert got[0]["text"] == "see skill://kb/lib/guide/SKILL.md"


# ---- the plugin build (RES-13, GW-6, GW-7) -------------------------------------------

KIT = {
    "skills/guide/SKILL.md": (
        "---\nname: guide\ndescription: Start at mail://inbox/_index.md.\n---\n\n"
        "Read mail://inbox/a and skill://lib/guide/SKILL.md.\n"
    ),
    "commands/ask.md": (
        "---\ndescription: Ask.\narguments:\n- name: topic\n  description: What.\n"
        "  required: true\n---\nAsk about {{ topic }}.\n"
    ),
}
GUIDE = "skill://lib/guide/SKILL.md"


def kitted(tmp_path, *libraries: Library) -> QuickMCP:
    mcp = QuickMCP("t", config={})
    for library in libraries:
        mcp.add_library(library)
    mcp.add_plugin(write(tmp_path / "kit", KIT), namespace="lib")
    return mcp


async def test_a_skill_names_a_library_address_in_the_gateways_form(tmp_path):
    mcp = kitted(tmp_path, Mail())
    async with over_http(mcp, header="kb+") as client:
        got = await request(client, "resources/read", uri="kb+" + GUIDE)
    assert got["contents"][0]["text"] == (
        "---\nname: guide\ndescription: Start at kb+mail://inbox/_index.md.\n---\n\n"
        "Read kb+mail://inbox/a and skill://kb/lib/guide/SKILL.md.\n"
    )
    async with over_http(mcp) as client:
        got = await request(client, "resources/read", uri=GUIDE)
    assert got["contents"][0]["text"] == KIT["skills/guide/SKILL.md"]


@pytest.mark.parametrize("given", ["mail://inbox/a", "kb+mail://inbox/a"])
async def test_a_commands_argument_naming_a_library_address_is_prefixed(
    tmp_path, given
):  # GW-7
    async with over_http(kitted(tmp_path, Mail()), header="kb+") as client:
        got = await client.get_prompt("lib_ask", {"topic": given})
    assert got.messages[0].content.text == "Ask about kb+mail://inbox/a.\n"


async def test_a_library_added_after_a_prefixed_build_is_written_into_the_next(
    tmp_path,
):
    mcp = kitted(tmp_path)
    async with over_http(mcp, header="kb+") as client:
        before = await request(client, "resources/read", uri="kb+" + GUIDE)
    async with over_http(mcp) as client:
        plain = await request(client, "resources/read", uri=GUIDE)
    assert "Read mail://inbox/a" in before["contents"][0]["text"]
    plain_build = next(b for k, b in mcp._plugins._memo.builds.items() if len(k) == 3)
    mcp.add_library(Mail())
    async with over_http(mcp, header="kb+") as client:
        after = await request(client, "resources/read", uri="kb+" + GUIDE)
    async with over_http(mcp) as client:
        again = await request(client, "resources/read", uri=GUIDE)
    assert "Read kb+mail://inbox/a" in after["contents"][0]["text"]
    assert again == plain
    assert plain_build in mcp._plugins._memo.builds.values()


async def test_a_prefixed_key_holds_the_library_schemes(tmp_path):
    mcp = kitted(tmp_path, Mail())
    plugins = mcp._plugins
    every = kubed.mcp.plugins._EVERY
    key = plugins._key(plugins._state, every, "kb+")
    assert key[3] == (*SCHEMES, "mail")
    assert len(plugins._key(plugins._state, every, None)) == 3
    assert plugins._schemes_in((0, None, "kb+")) == SCHEMES


# ---- what the server's tools send (RES-14, DLV-6, DLV-11) ----------------------------


def toolful() -> QuickMCP:
    _, mcp = mailed()

    @mcp.tool
    def hint() -> str:
        """Read mail://inbox/_index.md for the mail."""
        return "see mail://inbox/a and skill://lib/guide/SKILL.md"

    @mcp.tool
    def lookalikes() -> str:
        """Addresses that are not the library's."""
        return "xmail://a n8n+mail://a a.mail://a mail://a"

    @mcp.tool
    def link() -> list:
        """Links."""
        return [
            ResourceLink(type="resource_link", uri="mail://inbox/a", name="a"),
            TextContent(type="text", text="mail://inbox/a"),
        ]

    @mcp.tool
    def shaped() -> dict:
        """Structured."""
        return {"next": "mail://inbox/_next"}

    @mcp.tool
    def again() -> list:
        """Already written."""
        return [
            ResourceLink(type="resource_link", uri="kb+mail://inbox/a", name="a"),
            TextContent(type="text", text="kb+mail://inbox/a"),
        ]

    return mcp


async def test_a_tools_text_names_library_addresses_prefixed():
    mcp = toolful()
    async with over_http(mcp, header="kb+") as client:
        got = await client.call_tool("hint", {})
    assert got.content[0].text == (
        "see kb+mail://inbox/a and skill://kb/lib/guide/SKILL.md"
    )
    async with over_http(mcp) as client:
        got = await client.call_tool("hint", {})
    assert got.content[0].text == "see mail://inbox/a and skill://lib/guide/SKILL.md"
    async with over_http(mcp, header="kb+") as client:
        got = await client.call_tool("lookalikes", {})
    assert got.content[0].text == "xmail://a n8n+mail://a a.mail://a kb+mail://a"


async def test_a_tools_resource_link_uri_is_prefixed():
    async with over_http(toolful(), header="kb+") as client:
        got = await client.call_tool("link", {})
    link, text = got.content
    assert (str(link.uri), link.name) == ("kb+mail://inbox/a", "a")
    assert text.text == "kb+mail://inbox/a"


def tasked() -> QuickMCP:
    mcp = QuickMCP("t", components=[TasksComponent()], environ={})
    mcp.add_library(Mail())

    @mcp.tool(task=True)
    async def answer() -> int:
        return 42

    return mcp


async def test_a_task_tool_runs_behind_a_prefix():  # a CreateTaskResult passes the middleware
    async with over_http(tasked(), header="kb+") as client:
        task = await call_tool_task(client, "answer")
        assert (await task.result()).data == 42
    async with over_http(tasked(), header="kb+") as client:
        assert (await client.call_tool("answer", {})).data == 42


async def test_a_tools_structured_content_is_untouched():
    async with over_http(toolful(), header="kb+") as client:
        got = await client.call_tool("shaped", {})
    assert got.structured_content == {"next": "mail://inbox/_next"}


async def test_a_tools_description_is_prefixed_per_request():
    mcp = toolful()

    async def described(header):
        async with over_http(mcp, header=header) as client:
            return {t.name: t.description for t in await client.list_tools()}["hint"]

    assert await described("kb+") == "Read kb+mail://inbox/_index.md for the mail."
    assert await described(None) == "Read mail://inbox/_index.md for the mail."
    assert await described("gw+") == "Read gw+mail://inbox/_index.md for the mail."
    assert (await mcp.get_tool("hint")).description == (
        "Read mail://inbox/_index.md for the mail."
    )


async def test_two_clients_with_different_prefixes_see_their_own():
    mcp = toolful()
    async with (
        over_http(mcp, header="kb+") as one,
        over_http(mcp, header="gw+") as two,
    ):
        a = {t.name: t.description for t in await one.list_tools()}["hint"]
        b = {t.name: t.description for t in await two.list_tools()}["hint"]
        c = (await one.call_tool("hint", {})).content[0].text
        d = (await two.call_tool("hint", {})).content[0].text
    assert "kb+mail://" in a and "gw+mail://" in b
    assert c.startswith("see kb+mail://") and d.startswith("see gw+mail://")


async def test_a_link_already_prefixed_is_not_written_again():
    async with over_http(toolful(), header="kb+") as client:
        got = await client.call_tool("again", {})
    link, text = got.content
    assert str(link.uri) == "kb+mail://inbox/a"
    assert text.text == "kb+mail://inbox/a"


class Rows(Provider):
    async def _list_resources(self):
        return [Resource(uri="mail://inbox/a", name="a")]


async def test_list_resources_rows_name_a_library_address_prefixed():
    _, mcp = mailed()
    mcp.add_provider(Rows())
    async with over_http(
        mcp, header="kb+", headers={"X-MCP-Resources": "off"}
    ) as client:
        got = await client.call_tool("list_resources", {})
    rows = json.loads(got.content[0].text)["resources"]
    assert "kb+mail://inbox/a" in [r["uri"] for r in rows]


@pytest.mark.parametrize("mode", MODES)
async def test_instructions_name_library_addresses_prefixed(mode):
    _, mcp = mailed()
    mcp.instructions(lambda delivery: "Start at mail://inbox/_index.md.")
    async with over_http(mcp, header="kb+", mode=mode) as client:
        got = client.initialize_result or client.session.discover_result
    assert got.instructions == "Start at kb+mail://inbox/_index.md."


def writers(mcp):
    return [m for m in mcp.server.middleware if isinstance(m, _WriteThePrefix)]


def test_a_server_with_no_library_has_no_writer():
    class Bad(Library):
        scheme = "skill"

        @collection("x")
        def x(self, caller):
            return []

    mcp = QuickMCP("t")
    assert writers(mcp) == []
    mcp.add_library(Mail())
    assert len(writers(mcp)) == 1
    mcp.add_library(Post())
    assert len(writers(mcp)) == 1
    other = QuickMCP("t")
    with pytest.raises(ValueError):
        other.add_library(Bad())
    assert writers(other) == []


def test_a_plugin_brings_the_one_writer_a_library_shares(tmp_path):  # GW-10
    mcp = QuickMCP("t", config={})
    mcp.add_plugin(
        write(tmp_path / "kit", {"commands/ask.md": "Ask."}), namespace="lib"
    )
    assert len(writers(mcp)) == 1
    mcp.add_library(Mail())
    assert len(writers(mcp)) == 1


# ---- resource_link (RES-11) ----------------------------------------------------------


def linking() -> QuickMCP:
    _, mcp = mailed()

    @mcp.tool
    def send() -> list:
        """Send."""
        return resource_link(
            "mail://inbox/a",
            description="The first\nmessage.",
            annotations={"priority": 0.5, "audience": ["assistant"]},
        )

    @mcp.tool
    def written() -> list:
        """Already written."""
        return resource_link("kb+mail://inbox/a")

    @mcp.tool
    def guide() -> list:
        """A skill."""
        return resource_link("skill://lib/guide/SKILL.md")

    return mcp


async def test_resource_link_carries_the_prefix():
    async with over_http(linking(), header="kb+") as client:
        link, text = (await client.call_tool("send", {})).content
    assert (str(link.uri), link.name, link.description) == (
        "kb+mail://inbox/a",
        "inbox/a",
        "The first\nmessage.",
    )
    assert (link.annotations.priority, link.annotations.audience) == (
        0.5,
        ["assistant"],
    )
    assert text.text == "kb+mail://inbox/a: The first message."
    async with over_http(linking()) as client:
        link, text = (await client.call_tool("send", {})).content
    assert str(link.uri) == "mail://inbox/a"
    assert text.text == "mail://inbox/a: The first message."


async def test_resource_link_of_a_prefixed_address_writes_it_once():
    async with over_http(linking(), header="kb+") as client:
        link, text = (await client.call_tool("written", {})).content
    assert (str(link.uri), link.name, text.text) == (
        "kb+mail://inbox/a",
        "inbox/a",
        "kb+mail://inbox/a",
    )


def test_resource_link_off_a_request_is_plain():
    got = resource_link(
        "mail://inbox/a", name="first", title="First", mime_type="text/plain"
    )
    assert [b.model_dump(exclude_none=True, by_alias=True) for b in got] == [
        {
            "type": "resource_link",
            "uri": "mail://inbox/a",
            "name": "first",
            "title": "First",
            "mimeType": "text/plain",
        },
        {"type": "text", "text": "mail://inbox/a"},
    ]


async def test_resource_link_writes_a_skill_address_in_the_skills_form():
    async with over_http(linking(), header="kb+") as client:
        link, _ = (await client.call_tool("guide", {})).content
    assert (str(link.uri), link.name) == (
        "skill://kb/lib/guide/SKILL.md",
        "lib/guide/SKILL.md",
    )


def test_resource_link_refuses_bad_annotations():
    with pytest.raises(ValidationError):
        resource_link("mail://inbox/a", annotations={"priority": "high"})


# ---- GW-17: a tool's error is written as its result is ---------------------------------

REFUSAL = "read mail://inbox/_next?wait=30s first, as skill://lib/guide/SKILL.md says"
REFUSAL_KB = (
    "read kb+mail://inbox/_next?wait=30s first, as skill://kb/lib/guide/SKILL.md says"
)


class Refused(ToolError):
    """A server's own refusal type."""


class Outer:
    """A middleware the server adds before its first library: outside the writer. It
    keeps what a call raised, and raises a refusal of its own for ``outer``."""

    def __init__(self) -> None:
        self.raised: list[BaseException] = []

    async def __call__(self, context, call_next):
        if context.method != "tools/call":
            return await call_next(context)
        if context.message.name == "outer":
            raise ToolError(REFUSAL)
        try:
            return await call_next(context)
        except Exception as exc:
            self.raised.append(exc)
            raise


def refusing() -> tuple[Outer, QuickMCP]:
    """A server with a library and tools that refuse, naming its addresses."""
    outer = Outer()
    mcp = QuickMCP("t")
    mcp.add_middleware(outer)
    mcp.add_library(Mail())

    @mcp.tool
    def refuse() -> str:
        """Refuses."""
        raise ToolError(REFUSAL)

    @mcp.tool
    def typed() -> str:
        """Refuses with a type of its own, from a cause."""
        try:
            raise KeyError("inbox")
        except KeyError as exc:
            raise Refused(REFUSAL) from exc

    @mcp.tool
    def plain() -> str:
        """Refuses with no address."""
        raise ToolError("no")

    @mcp.tool(name="outer")
    def outer_() -> str:
        """Never runs: ``Outer`` refuses it."""
        return "ran"

    return outer, mcp


async def _error_text(client, name: str, arguments: dict | None = None) -> str:
    result = await client.call_tool(name, arguments or {}, raise_on_error=False)
    assert result.is_error
    return result.content[0].text


async def test_a_tools_error_names_addresses_in_the_gateways_form():
    _, mcp = refusing()
    async with over_http(mcp, header="kb+") as client:
        assert await _error_text(client, "refuse") == REFUSAL_KB
        assert await _error_text(client, "plain") == "no"
    async with over_http(mcp, query="gw+") as client:
        assert await _error_text(client, "refuse") == (
            REFUSAL_KB.replace("kb+", "gw+").replace("//kb/", "//gw/")
        )


async def test_with_no_prefix_a_tools_error_is_as_raised():
    _, mcp = refusing()
    async with over_http(mcp) as client:
        assert await _error_text(client, "refuse") == REFUSAL
    async with Client(mcp.server) as client:  # in memory: no request at all
        assert await _error_text(client, "refuse") == REFUSAL


async def test_a_tools_error_already_written_is_not_written_again():
    _, mcp = refusing()

    @mcp.tool
    def written() -> str:
        """Wrote its own prefix, as a server does before GW-17."""
        raise ToolError(REFUSAL_KB)

    async with over_http(mcp, header="kb+") as client:
        assert await _error_text(client, "written") == REFUSAL_KB


async def test_an_unexpected_failure_is_written_as_fastmcp_answers_it():
    mcp = QuickMCP("t", mask_error_details=False)
    mcp.add_library(Mail())

    @mcp.tool
    def broken() -> str:
        """Fails."""
        raise ValueError("mail://inbox/a is gone")

    async with over_http(mcp, header="kb+") as client:
        got = await _error_text(client, "broken")
    assert got == "Error calling tool 'broken': kb+mail://inbox/a is gone"


async def test_a_tools_error_keeps_its_type_and_its_cause():
    outer, mcp = refusing()
    async with over_http(mcp, header="kb+") as client:
        assert await _error_text(client, "typed") == REFUSAL_KB
    [raised] = outer.raised
    assert type(raised) is Refused
    assert isinstance(raised.__cause__, KeyError)
    assert str(raised) == REFUSAL_KB


async def test_an_error_raised_outside_the_writer_is_not_written():
    _, mcp = refusing()
    async with over_http(mcp, header="kb+") as client:
        assert await _error_text(client, "outer") == REFUSAL


async def test_the_read_resource_tools_miss_writes_its_reason():
    _, mcp = mailed()
    async with over_http(mcp, header="kb+") as client:
        with pytest.raises(ToolError) as tool:
            await client.call_tool("read_resource", {"uri": "kb+mail://inbox/moved"})
        with pytest.raises(MCPError) as read:
            await request(client, "resources/read", uri="kb+mail://inbox/moved")
    assert str(tool.value) == (
        "Resource not found: 'kb+mail://inbox/moved': moved to kb+mail://inbox/b"
    )
    # resources/read names the address as sent, and its reason as given (RES-24)
    assert read.value.error.message == (
        "Resource not found: 'kb+mail://inbox/moved': moved to mail://inbox/b"
    )


async def test_the_read_resource_tools_folder_read_is_written_when_sent_plain():
    _, mcp = mailed()
    async with over_http(mcp, header="kb+") as client:
        tool = await client.call_tool("read_resource", {"uri": "mail://inbox"})
        index = await request(client, "resources/read", uri="kb+mail://inbox/_index.md")
    assert tool.content[0].text == index["contents"][0]["text"]
    assert tool.content[0].text.startswith("kb+mail://inbox/")
