"""The client resolves once per request: ``current()`` and ``Inject[Client]`` (CLT-11, CLT-12)."""

from __future__ import annotations

import dataclasses
import logging

import anyio
import pytest
from fastmcp import Client as McpClient
from fastmcp import Context
from fastmcp.utilities.tests import asgi_server
from fastmcp_tasks.client import call_tool_task
from gateway_server import over_http
from mcp_types import Implementation
from starlette.requests import Request
from starlette.responses import JSONResponse

from kubed.mcp import Inject, QuickMCP
from kubed.mcp.client import Client, _Clients, current
from kubed.mcp.delivery import Resolved
from kubed.mcp.tasks import TasksComponent

pytestmark = pytest.mark.unit

NAMES = [
    ("claude-code", "claude"),
    ("antigravity-client", "antigravity"),
    ("codex-mcp-client", "codex"),
    ("gemini-cli-mcp-client", "gemini"),
    ("Visual Studio Code", "vscode"),
    ("Visual Studio Code - Insiders", "vscode"),
    ("cursor-vscode", "cursor"),
]


def server(header_prefix=None) -> QuickMCP:
    mcp = QuickMCP("t", header_prefix=header_prefix)

    @mcp.tool
    def who() -> dict:
        return dataclasses.asdict(current())

    return mcp


@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize(("sent", "short"), NAMES)
async def test_each_known_client_is_named_over_http(mode, sent, short):
    info = Implementation(name=sent, version="3.1")
    async with over_http(server(), mode=mode, client_info=info) as client:
        got = (await client.call_tool("who")).data
    assert got["name"] == short
    assert got["source"] == ("session" if mode == "legacy" else "request")
    assert got["raw_name"] == sent
    assert got["version"] == "3.1"


async def test_initialize_sees_the_client():
    mcp = server()
    seen: list[Resolved] = []

    @mcp.instructions
    def fn(resolved: Resolved) -> str:
        seen.append(resolved)
        return "hi"

    info = Implementation(name="codex-mcp-client", version="1")
    async with over_http(mcp, mode="legacy", client_info=info):
        pass
    assert seen
    assert seen[0].client.name == "codex"
    assert seen[0].client.source == "request"


async def test_a_gateways_clientinfo_is_skipped_over_http():
    agent = "claude-code/2.1.337 (claude-vscode, agent-sdk/0.3.337)"
    info = Implementation(name="agentgateway", version="1.8")
    async with over_http(
        server(), client_info=info, headers={"User-Agent": agent}
    ) as client:
        got = (await client.call_tool("who")).data
    assert got["name"] == "claude"
    assert got["source"] == "user_agent"
    assert got["raw_name"] is None
    assert got["user_agent"] == agent


@pytest.mark.parametrize(
    ("kind", "name"),
    [("header", "X-MCP-Client"), ("header", "Kb-Client"), ("query", "client")],
)
async def test_the_explicit_input_over_http(kind, name):
    info = Implementation(name="claude-code", version="1")
    sent = (
        {"params": {name: "acme"}} if kind == "query" else {"headers": {name: "acme"}}
    )
    async with over_http(server("Kb"), client_info=info, **sent) as client:
        got = (await client.call_tool("who")).data
    assert (got["name"], got["source"], got["raw_name"]) == (
        "acme",
        "explicit",
        "claude-code",
    )


async def test_a_bad_explicit_value_falls_to_the_clientinfo_with_one_warning(caplog):
    info = Implementation(name="claude-code", version="1")
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.delivery"):
        async with over_http(
            server(), client_info=info, params={"client": "not a token"}
        ) as client:
            got = (await client.call_tool("who")).data
            await client.call_tool("who")
    assert (got["name"], got["source"]) == ("claude", "request")
    warned = [
        r.getMessage()
        for r in caplog.records
        if "query parameter client" in r.getMessage()
    ]
    assert len(warned) == 1


async def test_the_client_is_resolved_once_per_request(monkeypatch):
    calls: list[int] = []
    plain = _Clients.resolve

    def counting(self, *args, **kwargs):
        calls.append(1)
        return plain(self, *args, **kwargs)

    monkeypatch.setattr(_Clients, "resolve", counting)
    mcp = QuickMCP("t")

    @mcp.resource("state://who")
    def who_resource() -> str:
        return current().name or "none"

    @mcp.tool
    async def many(ctx: Context, client: Inject[Client]) -> dict:
        current()
        current()
        current()
        read = await ctx.read_resource("state://who")
        return {"same": client == current(), "read": read.contents[0].content}

    info = Implementation(name="claude-code", version="1")
    async with over_http(mcp, mode="legacy", client_info=info) as c:
        await c.list_tools()  # the client's own lookup, so the call is one request
        calls.clear()
        got = (await c.call_tool("many")).data
    assert got == {"same": True, "read": "claude"}
    assert len(calls) == 1


async def test_inject_client_is_current_and_hidden():
    mcp = QuickMCP("t")

    @mcp.tool
    def tool(client: Inject[Client]) -> bool:
        return client == current() and client.name == "claude"

    @mcp.prompt
    def prompt(client: Inject[Client]) -> str:
        return str(client == current() and client.name == "claude")

    @mcp.resource("t://{x}")
    def template(x: str, client: Inject[Client]) -> str:
        return str(client == current() and client.name == "claude")

    info = Implementation(name="claude-code", version="1")
    async with over_http(mcp, client_info=info) as c:
        listed = {t.name: t for t in await c.list_tools()}
        assert "client" not in listed["tool"].input_schema.get("properties", {})
        assert (await c.call_tool("tool")).data is True
        got = await c.get_prompt("prompt")
        assert got.messages[0].content.text == "True"
        read = await c.read_resource("t://a")
        assert read[0].text == "True"
        prompts = {p.name: p for p in await c.list_prompts()}
        assert not [a for a in prompts["prompt"].arguments or [] if a.name == "client"]
        with pytest.raises(Exception, match="client"):
            await c.call_tool("tool", {"client": "x"})


async def test_off_a_request():
    assert current() == Client()
    mcp = server()
    info = Implementation(name="codex-mcp-client", version="9")
    async with McpClient(mcp.server, client_info=info) as c:
        got = (await c.call_tool("who")).data
    assert got["user_agent"] is None
    assert got["name"] == "codex"

    @mcp.custom_route("/who", methods=["GET"], name="who_route")
    async def route(request: Request) -> JSONResponse:
        return JSONResponse(dataclasses.asdict(current()))

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        url = str(running.app.url_path_for("who_route"))
        answer = await http.get(url, headers={"User-Agent": "codex-mcp-client/1"})
    assert answer.json()["user_agent"] == "codex-mcp-client/1"
    assert answer.json()["name"] == "codex"


async def test_a_worker_has_the_explicit_header_and_the_user_agent():
    mcp = QuickMCP("t", components=[TasksComponent()], environ={})

    @mcp.tool(task=True)
    async def who() -> dict:
        return dataclasses.asdict(current())

    with anyio.fail_after(30):
        async with over_http(mcp, headers={"X-MCP-Client": "claude"}) as c:
            task = await call_tool_task(c, "who")
            got = (await task.result()).data
        assert (got["name"], got["source"], got["raw_name"]) == (
            "claude",
            "explicit",
            None,
        )
        agent = {"User-Agent": "codex-mcp-client/1"}
        async with over_http(mcp, headers=agent) as c:
            task = await call_tool_task(c, "who")
            got = (await task.result()).data
        assert (got["name"], got["source"], got["raw_name"]) == (
            "codex",
            "user_agent",
            None,
        )


async def test_resolve_client_outside_a_call_is_refused():
    with pytest.raises(LookupError, match="transient"):
        await QuickMCP("t").resolve(Client)


def test_a_resolved_built_by_hand_has_a_default_client():
    resolved = Resolved(resources="on", listed=frozenset(), via="mcp", prefix=None)
    assert resolved.client == Client()


async def test_add_client_names_a_new_client_over_http():
    mcp = server()
    mcp.add_client("acme", client_info=("acme-",), user_agent=("acme-agent",))
    async with over_http(
        mcp, client_info=Implementation(name="acme-cli", version="2")
    ) as client:
        got = (await client.call_tool("who")).data
    assert (got["name"], got["raw_name"]) == ("acme", "acme-cli")
    async with over_http(mcp, headers={"User-Agent": "acme-agent/3"}) as client:
        got = (await client.call_tool("who")).data
    assert (got["name"], got["source"]) == ("acme", "user_agent")


async def test_add_client_replaces_a_weak_user_agent_row():
    mcp = server()
    mcp.add_client("mine", user_agent=("go-http-client",))
    async with over_http(mcp, headers={"User-Agent": "Go-http-client/1.1"}) as client:
        got = (await client.call_tool("who")).data
    assert got["name"] == "mine"
    other = server()
    async with over_http(other, headers={"User-Agent": "Go-http-client/1.1"}) as client:
        assert (await client.call_tool("who")).data["name"] == "antigravity"


async def test_add_client_row_applies_to_delivery_for_a_known_name():
    mcp = server()
    mcp.add_client("mine", client_info=("claude-code",))

    @mcp.delivery_default
    def fn(info):
        return None

    async with over_http(
        mcp, client_info=Implementation(name="claude-code", version="1")
    ) as client:
        assert (await client.call_tool("who")).data["name"] == "mine"


async def test_ignore_client_skips_a_proxy():
    mcp = server()
    mcp.ignore_client("my-proxy")
    agent = "claude-code/2.1.337"
    async with over_http(
        mcp,
        client_info=Implementation(name="my-proxy-1", version="1"),
        headers={"User-Agent": agent},
    ) as client:
        got = (await client.call_tool("who")).data
    assert (got["name"], got["source"], got["raw_name"]) == (
        "claude",
        "user_agent",
        None,
    )


async def test_a_bad_row_is_a_valueerror_and_adds_nothing():
    mcp = server()
    with pytest.raises(ValueError):
        mcp.add_client("Bad Name")
    with pytest.raises(ValueError):
        mcp.ignore_client("")
    async with over_http(
        mcp, client_info=Implementation(name="claude-code", version="1")
    ) as client:
        assert (await client.call_tool("who")).data["name"] == "claude"
