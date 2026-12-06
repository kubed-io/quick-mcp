"""A read's scopes open at FastMCP's low-level seam, before FastMCP looks its address up
(APP-19): its call slot, its resolution, its pin and its gateway prefix."""

from __future__ import annotations

import logging
import types
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastmcp import Client, Context, FastMCP
from gateway_server import KIT_TREE, kit, over_http
from mcp_types import INTERNAL_ERROR, Implementation
from plugin_server import write
from skill_server import request
from test_telemetry import duration_points

from kubed.mcp import DeliverySettings, Inject, QuickMCP, TelemetrySettings
from kubed.mcp._seam import _open_the_seam, _ReadScopes
from kubed.mcp.container import _CALL
from kubed.mcp.delivery import _RESOLVED
from kubed.mcp.plugins import View
from kubed.mcp.protocol import MCPError

pytestmark = pytest.mark.unit

GUIDE = "skill://lib/guide/SKILL.md"
INDEX = "skill://lib/guide/_index.md"


def counted(mcp) -> list[bool]:
    """A view on ``mcp`` that admits everything and records, for each of its calls,
    whether a call slot was open around it."""
    seen: list[bool] = []
    mcp.plugin_view(
        lambda: seen.append(_CALL.get() is not None) or View(None, lambda p: True)
    )
    return seen


@pytest.mark.parametrize("uri", [GUIDE, INDEX])
async def test_a_read_calls_the_view_once(tmp_path, uri):
    mcp = kit(tmp_path)
    seen = counted(mcp)
    async with Client(mcp.server) as client:
        await client.read_resource(uri)
    assert seen == [True]  # once, inside the read's call slot


async def test_a_prompt_render_calls_the_view_once(tmp_path):
    mcp = kit(tmp_path)
    seen = counted(mcp)
    async with Client(mcp.server) as client:
        await client.get_prompt("lib_ask", {"topic": "x"})
    assert seen == [True]


async def test_a_read_through_the_tool_calls_the_view_once(tmp_path):
    mcp = kit(tmp_path, config={"delivery": DeliverySettings(resources="off")})
    seen = counted(mcp)
    async with Client(mcp.server) as client:
        await client.call_tool("read_resource", {"uri": GUIDE})
    assert seen == [True]


async def test_the_read_scopes_stand_right_after_fastmcps_seam(tmp_path):
    from fastmcp.server.low_level import FastMCPServerMiddleware

    kinds = [type(m) for m in kit(tmp_path).server._mcp_server.middleware]
    at = kinds.index(FastMCPServerMiddleware)
    assert kinds[at + 1] is _ReadScopes
    assert kinds.count(_ReadScopes) == 1


async def test_a_prefixed_read_is_taken_before_fastmcp_looks_it_up(
    tmp_path, monkeypatch
):
    looked: list[str] = []
    canonical = FastMCP._canonical_resource_uri

    async def spy(self, uri, version=None):
        looked.append(uri)
        return await canonical(self, uri, version)

    monkeypatch.setattr(FastMCP, "_canonical_resource_uri", spy)
    async with over_http(kit(tmp_path), header="kb+") as client:
        read = await client.read_resource("skill://kb/lib/guide/SKILL.md")
    assert "# Guide" in read[0].text
    assert str(read[0].uri) == "skill://kb/lib/guide/SKILL.md"  # answered as sent
    assert looked == [GUIDE]


async def test_a_prefixed_miss_names_the_address_as_sent(tmp_path):
    async with over_http(kit(tmp_path), header="kb+") as client:
        with pytest.raises(MCPError) as caught:
            await request(client, "resources/read", uri="kb+prompt://lib/none.md")
    message = caught.value.error.message
    assert "kb+prompt://lib/none.md" in message
    assert "'prompt://lib/none.md'" not in message
    assert caught.value.error.data["uri"] == "kb+prompt://lib/none.md"


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_the_seam_resolves_as_the_middleware_does(tmp_path, mode):
    mcp = kit(tmp_path)
    viewed: list = []
    handled: list = []
    called: list = []

    @mcp.delivery_default
    def probed(info):
        if info is not None and info.name == "probe":
            return SimpleNamespace(resources=None, listed=None, via="local", max=None)
        return None

    def view() -> View:
        viewed.append(_RESOLVED.get())
        return View(None, lambda plugin: True)

    mcp.plugin_view(view)

    @mcp.resource("data://seen/{x}")
    def seen(x: str) -> str:
        handled.append(_RESOLVED.get())
        return x

    @mcp.tool
    def resolved() -> str:
        called.append(_RESOLVED.get())
        return "ok"

    probe = Implementation(name="probe", version="1")
    async with over_http(mcp, header="kb+", mode=mode, client_info=probe) as client:
        await client.read_resource("data://seen/1")
        await client.call_tool("resolved", {})
    assert len(viewed) == 1  # the read's: the tool call pins nothing
    assert viewed[0] is not None
    assert viewed[0] is handled[0]
    resolver, answer = viewed[0]
    assert resolver is mcp._resolver
    assert answer.via == "local"
    assert answer.prefix == "kb+"
    assert answer == called[0][1]  # as the component scope resolves a tools/call


async def test_a_reads_view_and_handler_share_one_call(tmp_path):
    mcp = kit(tmp_path)
    viewed: list = []
    handled: list = []

    def view() -> View:
        viewed.append(_CALL.get())
        return View(None, lambda plugin: True)

    mcp.plugin_view(view)

    @mcp.resource("data://seen/{x}")
    def seen(x: str) -> str:
        handled.append(_CALL.get())
        return x

    async with Client(mcp.server) as client:
        await client.read_resource("data://seen/1")
    assert viewed[0] is not None
    assert viewed == handled


@pytest.mark.parametrize("outer", ["tool", "resource"])
async def test_a_nested_read_opens_its_own_call(tmp_path, outer):
    mcp = kit(tmp_path)
    calls: list = []

    @mcp.resource("data://seen/{x}")
    def seen(x: str) -> str:
        calls.append(_CALL.get())
        return x

    @mcp.tool
    async def reads(ctx: Context) -> str:
        calls.append(_CALL.get())
        await ctx.read_resource("data://seen/1")
        return "ok"

    @mcp.resource("data://reads/{x}")
    async def reading(x: str, ctx: Context) -> str:
        calls.append(_CALL.get())
        await ctx.read_resource("data://seen/1")
        return x

    async with Client(mcp.server) as client:
        if outer == "tool":
            await client.call_tool("reads", {})
        else:
            await client.read_resource("data://reads/1")
    assert len(calls) == 2
    assert None not in calls
    assert calls[0] is not calls[1]


async def test_a_failed_pin_fails_the_read_and_is_logged_once(
    tmp_path, caplog, metered
):
    mcp = QuickMCP(
        "seam-failed-pin", config={"telemetry": TelemetrySettings(otel=True)}
    )
    mcp.add_plugin(write(tmp_path / "kit", KIT_TREE), namespace="lib")

    def broken() -> View:
        raise RuntimeError("view")

    mcp.plugin_view(broken)
    with caplog.at_level(logging.ERROR, logger="kubed.mcp.plugins"):
        async with Client(mcp.server) as client:
            with pytest.raises(MCPError) as caught:
                await request(client, "resources/read", uri=GUIDE)
    error = caught.value.error
    assert (error.code, error.message) == (INTERNAL_ERROR, "Internal server error")
    logged = [
        # with otel on, a record's message ends in its trace and span ids
        r.getMessage().partition(" trace_id=")[0]
        for r in caplog.records
        if r.name == "kubed.mcp.plugins"
    ]
    assert logged == ["plugin pin failed: RuntimeError: view"]
    (point,) = [
        p
        for p in duration_points(metered, "seam-failed-pin")
        if p.attributes["mcp.method.name"] == "resources/read"
    ]
    assert (point.attributes["rpc.status_code"], point.attributes["error.type"]) == (
        "-32603",
        "-32603",
    )


class Held:
    """A transient a read's handler asks for, torn down as its call ends."""


def held_read(name: str, teardown, otel: bool = False) -> QuickMCP:
    """A server ``name`` whose ``data://held/{x}`` asks for a ``Held``, whose context
    manager runs ``teardown`` as it exits. With ``otel``, take ``metered`` first: a
    server with otel on configures the SDK when nothing has."""
    mcp = QuickMCP(name, config={"telemetry": TelemetrySettings(otel=otel)})

    @asynccontextmanager
    async def hold():
        yield Held()
        teardown()

    mcp.transient(Held, hold)

    @mcp.resource("data://held/{x}")
    def read(x: str, held: Inject[Held]) -> str:
        return x

    return mcp


async def test_a_reads_transients_are_torn_down_inside_its_context(tmp_path):
    from fastmcp.server.dependencies import get_context

    found: list = []
    mcp = held_read("seam-held", lambda: found.append(get_context()))
    async with Client(mcp.server) as client:
        read = await client.read_resource("data://held/1")
    assert read[0].text == "1"
    assert len(found) == 1
    assert isinstance(found[0], Context)


async def test_a_reads_failed_teardown_is_counted_as_an_error(tmp_path, metered):
    def teardown() -> None:
        raise RuntimeError("teardown")

    mcp = held_read("seam-failed-teardown", teardown, otel=True)
    async with Client(mcp.server) as client:
        with pytest.raises(MCPError) as caught:
            await request(client, "resources/read", uri="data://held/1")
    assert caught.value.error.code == INTERNAL_ERROR
    (point,) = [
        p
        for p in duration_points(metered, "seam-failed-teardown")
        if p.attributes["mcp.method.name"] == "resources/read"
    ]
    assert point.attributes["error.type"] == "RuntimeError"


async def test_a_server_without_the_seam_warns_once_and_still_serves(tmp_path, caplog):
    from fastmcp.server.low_level import FastMCPServerMiddleware

    mcp = kit(tmp_path)
    middleware = mcp.server._mcp_server.middleware
    middleware[:] = [
        m
        for m in middleware
        if not isinstance(m, (FastMCPServerMiddleware, _ReadScopes))
    ]
    scopes = _ReadScopes(mcp._container, mcp._resolver, mcp._plugins)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="kubed.mcp._seam"):
        _open_the_seam(mcp.server, scopes)
    warnings = [r for r in caplog.records if r.name == "kubed.mcp._seam"]
    assert [r.levelno for r in warnings] == [logging.WARNING]
    assert "no FastMCPServerMiddleware" in warnings[0].getMessage()
    assert not any(isinstance(m, _ReadScopes) for m in middleware)
    async with Client(mcp.server) as client:
        read = await client.read_resource(GUIDE)
    assert "# Guide" in read[0].text


def test_a_server_without_a_low_level_server_warns_once(tmp_path, caplog):
    mcp = kit(tmp_path)
    scopes = _ReadScopes(mcp._container, mcp._resolver, mcp._plugins)
    with caplog.at_level(logging.WARNING, logger="kubed.mcp._seam"):
        _open_the_seam(types.SimpleNamespace(), scopes)
    warnings = [r for r in caplog.records if r.name == "kubed.mcp._seam"]
    assert [r.levelno for r in warnings] == [logging.WARNING]
    assert "AttributeError" in warnings[0].getMessage()
