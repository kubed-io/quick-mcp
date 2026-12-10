"""``X-MCP-Show``: tools listed whatever the client can take (DLV-2 to DLV-5, DLV-11,
DLV-12, DLV-16, DLV-22 to DLV-24)."""

from __future__ import annotations

import logging

import pytest
from fastmcp.server.middleware.authorization import AuthMiddleware
from gateway_server import kit, over_http
from plugin_server import copy

from kubed.mcp import DeliverySettings, Middleware, QuickMCP
from kubed.mcp import delivery as delivery_module

pytestmark = pytest.mark.unit

META = "io.kubed/delivery"
# What Hide removes from every listing: stand-ins a client is shown only by name.
HIDDEN = frozenset({"stand_in", "other", "locked", "barred"})


class Hide(Middleware):
    """A server's own listing filter, as one that hides a stand-in tool."""

    async def on_list_tools(self, context, call_next):
        return [t for t in await call_next(context) if t.name not in HIDDEN]


def server(delivery=None, header_prefix=None, default=None) -> QuickMCP:
    mcp = QuickMCP(
        "t",
        config={} if delivery is None else {"delivery": delivery},
        header_prefix=header_prefix,
    )
    if default is not None:
        mcp.delivery_default(default)

    @mcp.tool
    def everyday() -> str:
        return "everyday"

    @mcp.tool
    def stand_in() -> str:
        return "stand_in"

    @mcp.tool
    def other() -> str:
        return "other"

    @mcp.tool(auth=lambda ctx: False)
    def locked() -> str:
        return "locked"

    @mcp.tool
    def barred() -> str:
        return "barred"

    @mcp.tool
    def seen() -> list[str]:
        return list(delivery_module.current().show)

    mcp.add_middleware(Hide())
    return mcp


async def seen(client) -> list[str]:
    return (await client.call_tool("seen", {})).data


async def names(client) -> list[str]:
    return [t.name for t in await client.list_tools()]


def warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "kubed.mcp.delivery" and r.levelno == logging.WARNING
    ]


# ---- the input (DLV-2 to DLV-5, DLV-16) -----------------------------------------


@pytest.mark.parametrize("by", ["header", "query"])
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("stand_in", ["stand_in"]),
        (" stand_in , other ", ["stand_in", "other"]),
        ("other,stand_in,other", ["other", "stand_in"]),
        ("stand_in,,", ["stand_in"]),
        ("Stand_In", ["Stand_In"]),  # a tool name is compared as sent
        ("none", []),
        (" NONE ", []),
    ],
)
async def test_show_values(by, raw, expected):
    where = (
        {"headers": {"X-MCP-Show": raw}}
        if by == "header"
        else {"params": {"show": raw}}
    )
    async with over_http(server(), **where) as client:
        assert await seen(client) == expected


async def test_nothing_sent_shows_nothing():
    async with over_http(server()) as client:
        assert await seen(client) == []
        assert "stand_in" not in await names(client)


@pytest.mark.parametrize(
    ("options", "sent", "expected"),
    [
        (
            {"header_prefix": "Kb"},
            {"headers": {"Kb-Show": "a", "X-MCP-Show": "b"}},
            "a",
        ),
        ({}, {"headers": {"X-MCP-Show": "b"}, "params": {"show": "c"}}, "b"),
        ({"delivery": DeliverySettings(show="d")}, {"params": {"show": "c"}}, "c"),
        ({"delivery": DeliverySettings(show="d")}, {}, "d"),
        ({"delivery": {"show": "d"}}, {}, "d"),
    ],
)
async def test_each_source_in_order(options, sent, expected):  # DLV-3
    async with over_http(server(**options), **sent) as client:
        assert await seen(client) == [expected]


async def test_an_empty_value_is_no_value(caplog):
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.delivery"):
        async with over_http(
            server(), headers={"X-MCP-Show": ""}, params={"show": "other"}
        ) as client:
            assert await seen(client) == ["other"]
    assert not warnings(caplog)


@pytest.mark.parametrize(
    "bad",
    [",", " , ", ",".join(f"t{i}" for i in range(65)), "x" * 129],
)
async def test_a_value_not_taken_falls_to_the_next_source(bad, caplog):  # DLV-5
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.delivery"):
        async with over_http(
            server(), headers={"X-MCP-Show": bad}, params={"show": "other"}
        ) as client:
            assert await seen(client) == ["other"]
    assert any(m.startswith("header X-MCP-Show ") for m in warnings(caplog))


async def test_sixty_four_names_and_a_128_character_name_are_taken():
    many = [f"t{i}" for i in range(63)] + ["x" * 128]
    async with over_http(server(), headers={"X-MCP-Show": ",".join(many)}) as client:
        assert await seen(client) == many


async def test_an_invalid_config_value_warns_once_at_build(caplog):  # DLV-4
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.delivery"):
        mcp = server(DeliverySettings(show=","))
    assert [m for m in warnings(caplog) if "config delivery.show" in m]
    async with over_http(mcp) as client:
        assert await seen(client) == []


@pytest.mark.parametrize("answer", [["other", "stand_in"], "other,stand_in"])
async def test_delivery_default_gives_show(answer):  # DLV-14
    class Answer:
        show = answer

    async with over_http(server(default=lambda info: Answer())) as client:
        assert await seen(client) == ["other", "stand_in"]


async def test_a_delivery_default_without_show_leaves_it():
    class Answer:
        resources = "off"

    mcp = server(DeliverySettings(show="other"), default=lambda info: Answer())
    async with over_http(mcp) as client:
        assert await seen(client) == ["other"]


# ---- the listing (DLV-22) --------------------------------------------------------


@pytest.mark.parametrize(
    "where",
    [
        {"headers": {"X-MCP-Show": "stand_in"}},
        {"params": {"show": "stand_in"}},
        {"options": {"delivery": DeliverySettings(show="stand_in")}},
        {"options": {"header_prefix": "Kb"}, "headers": {"Kb-Show": "stand_in"}},
    ],
)
async def test_a_tool_a_server_filter_removed_is_listed(where):
    options = where.pop("options", {})
    async with over_http(server(**options), **where) as client:
        assert "stand_in" in await names(client)
        assert "other" not in await names(client)


async def test_added_back_after_the_listing_in_shows_order():
    sent = {"X-MCP-Show": "other,everyday,stand_in,other"}
    async with over_http(server(), headers=sent) as client:
        assert await names(client) == ["everyday", "seen", "other", "stand_in"]


async def test_show_only_shows_and_calls_answer_as_before():
    async with over_http(server()) as client:
        assert (await client.call_tool("stand_in", {})).data == "stand_in"
    async with over_http(server(), headers={"X-MCP-Show": "everyday"}) as client:
        assert await names(client) == ["everyday", "seen"]


async def test_kubed_mcps_own_resource_tools_are_shown(tmp_path):  # DLV-6
    mcp = QuickMCP("t")
    mcp.add_plugin(copy(tmp_path))
    async with over_http(mcp) as client:
        assert "read_resource" not in await names(client)
    async with over_http(mcp, headers={"X-MCP-Show": "read_resource"}) as client:
        listed = await names(client)
        assert "read_resource" in listed and "list_resources" not in listed


async def test_the_step_runs_after_a_filter_added_later():
    mcp = server()

    class HideEveryday(Middleware):
        async def on_list_tools(self, context, call_next):
            return [t for t in await call_next(context) if t.name != "everyday"]

    mcp.add_middleware(HideEveryday())
    async with over_http(mcp, headers={"X-MCP-Show": "everyday"}) as client:
        assert await names(client) == ["seen", "everyday"]


async def test_the_tool_as_served_not_as_a_middleware_rewrote_it():
    mcp = server()

    class Rename(Middleware):
        async def on_list_tools(self, context, call_next):
            return [
                t.model_copy(update={"description": "rewritten"})
                for t in await call_next(context)
            ]

    mcp.add_middleware(Rename())

    @mcp.tool
    def described() -> str:
        """As registered."""
        return ""

    class HideDescribed(Middleware):
        async def on_list_tools(self, context, call_next):
            return [t for t in await call_next(context) if t.name != "described"]

    mcp.add_middleware(HideDescribed())
    async with over_http(mcp, headers={"X-MCP-Show": "described"}) as client:
        tools = {t.name: t.description for t in await client.list_tools()}
    assert tools["described"] == "As registered."
    assert tools["everyday"] == "rewritten"


async def test_an_added_back_description_is_prefixed(tmp_path):  # GW-10
    mcp = kit(tmp_path)

    @mcp.tool
    def hint() -> str:
        """Start at skill://lib/guide/SKILL.md."""
        return ""

    class HideHint(Middleware):
        async def on_list_tools(self, context, call_next):
            return [t for t in await call_next(context) if t.name != "hint"]

    mcp.add_middleware(HideHint())
    async with over_http(mcp, header="kb+", headers={"X-MCP-Show": "hint"}) as client:
        tools = {t.name: t.description for t in await client.list_tools()}
    assert tools["hint"] == "Start at skill://kb/lib/guide/SKILL.md."


# ---- what it never shows (DLV-23) ------------------------------------------------


async def test_a_name_not_served_is_ignored_with_one_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.delivery"):
        async with over_http(
            server(), mode="legacy", headers={"X-MCP-Show": "nope,stand_in"}
        ) as client:
            assert await names(client) == ["everyday", "seen", "stand_in"]
            await names(client)
    said = [m for m in warnings(caplog) if "'nope'" in m]
    assert said == [
        "show names 'nope', which this server does not serve to this request: "
        "it is ignored"
    ]


async def test_a_tool_its_own_auth_refuses_is_not_shown(caplog):
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.delivery"):
        sent = {"X-MCP-Show": "locked,other"}
        async with over_http(server(), headers=sent) as client:
            listed = await names(client)
    assert "locked" not in listed and "other" in listed
    assert [m for m in warnings(caplog) if "'locked'" in m]


async def test_a_tool_an_auth_middleware_refuses_is_not_shown():
    mcp = server()
    mcp.add_middleware(AuthMiddleware(auth=lambda ctx: ctx.component.name != "barred"))
    async with over_http(mcp, headers={"X-MCP-Show": "barred,stand_in"}) as client:
        listed = await names(client)
    assert "barred" not in listed and "stand_in" in listed


async def test_a_tool_visibility_hides_is_not_shown(caplog):
    mcp = server()
    mcp.server.disable(names={"stand_in"})
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.delivery"):
        async with over_http(mcp, headers={"X-MCP-Show": "stand_in,other"}) as client:
            listed = await names(client)
    assert "stand_in" not in listed and "other" in listed
    assert [m for m in warnings(caplog) if "'stand_in'" in m]


# ---- what it reports (DLV-11, DLV-12, DLV-24) ------------------------------------


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_the_echo_carries_show(mode):
    sent = {"X-MCP-Show": "stand_in,nope"}
    async with over_http(server(), mode=mode, headers=sent) as client:
        result = client.initialize_result or client.session.discover_result
        assert result.meta[META]["show"] == ["stand_in", "nope"]


async def test_instructions_get_show():
    mcp = server()
    mcp.instructions(lambda d: f"shown: {','.join(d.show)}")
    async with over_http(mcp, headers={"X-MCP-Show": "stand_in"}) as client:
        assert client.instructions == "shown: stand_in"


async def test_a_servers_middleware_reads_show_through_current():
    mcp = server()
    heard = []

    class Honour(Middleware):
        async def on_list_tools(self, context, call_next):
            heard.append(delivery_module.current().show)
            return await call_next(context)

    mcp.add_middleware(Honour())
    async with over_http(mcp, headers={"X-MCP-Show": "stand_in"}) as client:
        await names(client)
    assert heard == [("stand_in",)]
