"""Hotline's a2a:// library written against the public interface only (RES-3)."""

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


def tenant(caller: Caller) -> str:
    found = caller.headers.get("hotline-tenant")
    if not found:
        raise NotFound("tenant")
    return found[0]


def member(caller: Caller) -> tuple[str, str]:
    found = caller.headers.get("hotline-member")
    if not found:
        raise NotFound("member")
    return tenant(caller), found[0]


def selection(caller: Caller) -> set[str] | None:
    found = caller.headers.get("hotline-agents")
    if not found:
        return None
    return {name.strip() for each in found for name in each.split(",")}


class A2A(Library):
    """Agents, tasks and the caller's mail."""

    scheme = "a2a"

    def __init__(self, hub: Hub, inbox: Inbox) -> None:
        self.hub, self.inbox = hub, inbox

    @collection("agents", description="The agents this caller can message.")
    async def agents(self, caller: Caller) -> list[Entry]:
        return [
            Entry(f"agents/{a.namespace}/{a.name}", a.name, a.summary)
            for a in await self.hub.agents(tenant(caller), selection(caller))
        ]

    @item("agents/{namespace}/{name}", description="An agent's A2A card.")
    async def card(self, caller: Caller, namespace: str, name: str):
        return await self.hub.card(tenant(caller), selection(caller), namespace, name)

    @item("tasks/{task_id}", description="One of the caller's tasks.")
    async def task(self, caller: Caller, task_id: str):
        return await self.hub.task(tenant(caller), task_id)

    @collection("inbox", description="The caller's mail, read-only.")
    async def mail(self, caller: Caller) -> list[Entry]:
        return [
            Entry(f"inbox/{m.id}", m.id, m.subject)
            for m in await self.hub.peek(member(caller))
        ]

    @item("inbox/{message_id}", description="One message.")
    async def message(self, caller: Caller, message_id: str):
        return await self.hub.message(member(caller), message_id)

    @special(
        "inbox/_next",
        description="Acknowledges what you last read, then gives the next message.",
        listed=False,
    )
    async def cursor(self, caller: Caller):
        return await self.hub.next_message(member(caller))


# LIBRARY-END
# ---- the test's own: an invented hub ------------------------------------------------


@dataclass
class Agent:
    namespace: str
    name: str
    summary: str


@dataclass
class Mail:
    id: str
    subject: str


@dataclass
class Hub:
    agent_list: list[Agent] = field(
        default_factory=lambda: [
            Agent("ns", "alpha", "first"),
            Agent("ns", "beta", "second"),
        ]
    )
    tasks: dict[tuple[str, str], str] = field(
        default_factory=lambda: {("red", "t1"): "red task", ("blue", "t2"): "blue task"}
    )
    boxes: dict[tuple[str, str], list[Mail]] = field(
        default_factory=lambda: {
            ("red", "m1"): [Mail("a", "hello"), Mail("b", "again")]
        }
    )
    calls: list[tuple] = field(default_factory=list)

    async def agents(self, tenant, chosen):
        return [a for a in self.agent_list if chosen is None or a.name in chosen]

    async def card(self, tenant, chosen, namespace, name):
        for a in await self.agents(tenant, chosen):
            if (a.namespace, a.name) == (namespace, name):
                return {"name": a.name, "tenant": tenant}
        return None

    async def task(self, tenant, task_id):
        return self.tasks.get((tenant, task_id))

    async def peek(self, who):
        return list(self.boxes.get(who, []))

    async def message(self, who, message_id):
        for m in self.boxes.get(who, []):
            if m.id == message_id:
                return m.subject
        return None

    async def next_message(self, who):
        self.calls.append(("next", who))
        box = self.boxes.get(who)
        if not box:
            return None
        return box.pop(0).subject


RED = {"Hotline-Tenant": "red", "Hotline-Member": "m1"}


def served() -> tuple[Hub, QuickMCP]:
    hub = Hub()
    mcp = QuickMCP("t")
    mcp._container.provide(Hub, hub)
    mcp._libraries._register(A2A, "test")  # built by the container, by annotation
    return hub, mcp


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


async def test_an_item_is_read_for_its_tenant():
    _, mcp = served()
    async with over_http(mcp, headers=RED) as client:
        assert await read(client, "a2a://tasks/t1") == "red task"
        assert "alpha" in await read(client, "a2a://agents/ns/alpha")


async def test_a_task_of_another_tenant_is_a_miss():
    _, mcp = served()
    async with over_http(mcp, headers=RED) as client:
        with pytest.raises(MCPError, match="Resource not found"):
            await client.read_resource("a2a://tasks/t2")


async def test_a_caller_with_no_tenant_or_member_is_a_miss():
    _, mcp = served()
    async with over_http(mcp, headers={"Hotline-Tenant": "red"}) as client:
        for uri in ("a2a://inbox/a", "a2a://inbox/_next"):
            with pytest.raises(MCPError, match="Resource not found"):
                await client.read_resource(uri)
    async with over_http(mcp) as client:
        with pytest.raises(MCPError, match="Resource not found"):
            await client.read_resource("a2a://tasks/t1")


async def test_next_moves_along_the_box_each_read():
    hub, mcp = served()
    async with over_http(mcp, headers=RED) as client:
        assert await read(client, "a2a://inbox/_next") == "hello"
        assert await read(client, "a2a://inbox/_next") == "again"
    assert hub.calls == [("next", ("red", "m1"))] * 2


async def test_a_message_is_read_by_its_member():
    _, mcp = served()
    async with over_http(mcp, headers=RED) as client:
        assert await read(client, "a2a://inbox/b") == "again"
        with pytest.raises(MCPError, match="Resource not found"):
            await client.read_resource("a2a://inbox/zzz")


async def test_an_agent_outside_the_selection_is_a_miss():
    _, mcp = served()
    sent = {**RED, "Hotline-Agents": "alpha"}
    async with over_http(mcp, headers=sent) as client:
        assert "alpha" in await read(client, "a2a://agents/ns/alpha")
        with pytest.raises(MCPError, match="Resource not found"):
            await client.read_resource("a2a://agents/ns/beta")


async def test_a_collection_is_listed_by_its_hook_for_the_request():
    _, mcp = served()
    libraries = _LIBRARIES[mcp.server]

    @mcp.tool
    async def listing(uri: str) -> list[str]:
        return [e.path for e in await libraries.entries(uri)]

    async with over_http(mcp, headers={**RED, "Hotline-Agents": "beta"}) as client:
        got = await client.call_tool("listing", {"uri": "a2a://agents"})
        assert got.data == ["agents/ns/beta"]
        got = await client.call_tool("listing", {"uri": "a2a://inbox"})
        assert got.data == ["inbox/a", "inbox/b"]
    async with over_http(mcp, headers={"Hotline-Tenant": "red"}) as client:
        got = await client.call_tool(
            "listing", {"uri": "a2a://inbox"}, raise_on_error=False
        )
        assert got.is_error  # no member: NotFound is the hook's, not a list


async def test_a_value_comes_from_the_query_too():
    _, mcp = served()

    class Q(Library):
        scheme = "q"

        @item("echo")
        def echo(self, caller):
            return caller.query["v"][0]

    mcp.add_library(Q())
    async with over_http(mcp, params={"v": "from-query"}) as client:
        assert await read(client, "q://echo") == "from-query"


async def test_only_the_collections_are_listed():
    # The templates are listed beside them (RES-9).
    _, mcp = served()
    async with over_http(mcp, headers=RED) as client:
        rows = await client.list_resources()
        assert [(r.uri, r.mime_type) for r in rows] == [
            ("a2a://agents", "inode/directory"),
            ("a2a://inbox", "inode/directory"),
        ]
        templates = await client.list_resource_templates()
        assert [t.uri_template for t in templates] == [
            "a2a://agents/{namespace}/{name}",
            "a2a://tasks/{task_id}",
            "a2a://inbox/{message_id}",
        ]


async def test_the_agents_are_a_folder():
    _, mcp = served()
    async with over_http(mcp, headers=RED) as client:
        assert await read(client, "a2a://agents/_index.md") == (
            "a2a://agents/ns/alpha: first\n"
            "a2a://agents/ns/beta: second\n"
            "a2a://agents/{namespace}/{name}: An agent's A2A card.\n"
        )
        with pytest.raises(MCPError, match=r"a2a://agents/_index\.md"):
            await client.read_resource("a2a://agents")
        page = await read_directory(client, uri="a2a://agents")
        assert [r["uri"] for r in page["resources"]] == [
            "a2a://agents/ns/alpha",
            "a2a://agents/ns/beta",
        ]
    async with over_http(mcp, headers={**RED, "Hotline-Agents": "beta"}) as client:
        assert await read(client, "a2a://agents/_index.md") == (
            "a2a://agents/ns/beta: second\n"
            "a2a://agents/{namespace}/{name}: An agent's A2A card.\n"
        )


async def test_the_inbox_is_a_folder_without_its_cursor():
    hub, mcp = served()
    async with over_http(mcp, headers=RED) as client:
        index = await read(client, "a2a://inbox/_index.md")
        assert index == (
            "a2a://inbox/a: hello\n"
            "a2a://inbox/b: again\n"
            "a2a://inbox/{message_id}: One message.\n"
        )
        assert "_next" not in index
        rows = json.loads(await read(client, "a2a://inbox/_index.json"))
        assert [(r["uri"], r["name"], r["description"]) for r in rows] == [
            ("a2a://inbox/a", "a", "hello"),
            ("a2a://inbox/b", "b", "again"),
        ]
        with pytest.raises(MCPError, match=r"a2a://inbox/_index\.md"):
            await client.read_resource("a2a://inbox")
        page = await read_directory(client, uri="a2a://inbox")
        assert [(r["uri"], r["name"], r["description"]) for r in page["resources"]] == [
            ("a2a://inbox/a", "a", "hello"),
            ("a2a://inbox/b", "b", "again"),
        ]
        assert hub.calls == []
        assert await read(client, "a2a://inbox/_next") == "hello"


async def test_a_non_member_has_no_inbox_folder():
    _, mcp = served()
    async with over_http(mcp, headers={"Hotline-Tenant": "red"}) as client:
        for uri in ("a2a://inbox/_index.md", "a2a://inbox"):
            with pytest.raises(MCPError) as error:
                await client.read_resource(uri)
            assert "Resource not found" in str(error.value)
            assert "is a folder" not in str(error.value)
        with pytest.raises(MCPError, match="Directory not found"):
            await read_directory(client, uri="a2a://inbox")


async def test_hotline_behind_a_gateway():
    _, mcp = served()

    @mcp.tool
    def send_message() -> list:
        """Send."""
        return resource_link("a2a://tasks/t1")

    async with over_http(mcp, header="kb+", headers=RED) as client:
        index = await read(client, "kb+a2a://inbox/_index.md")
        assert index == (
            "kb+a2a://inbox/a: hello\n"
            "kb+a2a://inbox/b: again\n"
            "kb+a2a://inbox/{message_id}: One message.\n"
        )
        assert await read(client, "kb+a2a://inbox/_next") == "hello"
        link, _ = (await client.call_tool("send_message", {})).content
        assert str(link.uri) == "kb+a2a://tasks/t1"


async def test_hotline_lists_and_completes_for_its_caller():
    from test_library_delivery import complete

    hub, mcp = served()
    sent = {**RED, "Hotline-Agents": "alpha"}
    async with over_http(mcp, headers=sent) as client:
        rows = await client.list_resources()
        templates = await client.list_resource_templates()
        assert [(r.uri, r.mime_type) for r in rows] == [
            ("a2a://agents", "inode/directory"),
            ("a2a://inbox", "inode/directory"),
        ]
        assert [t.uri_template for t in templates] == [
            "a2a://agents/{namespace}/{name}",
            "a2a://tasks/{task_id}",
            "a2a://inbox/{message_id}",
        ]
        assert not [r for r in rows if "_next" in str(r.uri)]
        assert not [t for t in templates if "_next" in t.uri_template]
        agent = "a2a://agents/{namespace}/{name}"
        got = await complete(client, agent, "name", "", {"namespace": "ns"})
        assert got.values == ["alpha"]
        assert (await complete(client, agent, "namespace")).values == ["ns"]
        task = "a2a://tasks/{task_id}"
        assert (await complete(client, task, "task_id")).values == []
        inbox = "a2a://inbox/{message_id}"
        for _ in range(2):
            assert (await complete(client, inbox, "message_id")).values == ["a", "b"]
    assert hub.calls == []
    assert [m.id for m in hub.boxes[("red", "m1")]] == ["a", "b"]
    async with over_http(mcp) as client:
        got = await complete(
            client, "a2a://agents/{namespace}/{name}", "name", "", {"namespace": "ns"}
        )
        assert got.values == []
