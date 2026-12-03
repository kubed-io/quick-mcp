"""The gateway prefix: read from the request (GW-2, GW-3), written into text (GW-5, GW-11)."""

from __future__ import annotations

import logging

import pytest
from fastmcp import Client
from fastmcp.server.dependencies import _background_task_headers
from gateway_server import kit, over_http

from kubed.mcp import QuickMCP
from kubed.mcp.gateway import prefix, prefixed

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see skill://a/SKILL.md", "see skill://kb/a/SKILL.md"),
        ("prompt://a/x.md agent://a/y.md", "kb+prompt://a/x.md kb+agent://a/y.md"),
        (
            "prompts://a/x.md prompt://a/x.md agent://a/y.md",
            "prompts://a/x.md kb+prompt://a/x.md kb+agent://a/y.md",
        ),  # a plural address is not prefixed
        ("rule://a/x.md", "kb+rule://a/x.md"),
        ("(skill://a) /skill://a", "(skill://kb/a) /skill://kb/a"),
        (
            "kb+skill://a xx+skill://a myskill://a my.skill://a my-skill://a 9skill://a",
            "skill://kb/a xx+skill://a myskill://a my.skill://a my-skill://a 9skill://a",
        ),
        ("https://example.com/x", "https://example.com/x"),
    ],
)
def test_prefixed_follows_gw5(text, expected):
    assert prefixed(text, "kb+") == expected
    assert prefixed(expected, "kb+") == expected  # idempotent


def test_prefixed_without_a_prefix_is_the_text():
    text = "skill://a"
    assert prefixed(text, None) is text


@pytest.mark.parametrize("bad", ["kb", "+kb+", "9kb+", "k b+", "", "kb+/"])
def test_prefixed_refuses_an_invalid_prefix(bad):
    with pytest.raises(ValueError):
        prefixed("skill://a", bad)


def server() -> QuickMCP:
    mcp = QuickMCP("gw")

    @mcp.tool
    def seen() -> str | None:
        return prefix()

    return mcp


async def seen(client: Client) -> str | None:
    return (await client.call_tool("seen", {})).data


async def test_the_header_names_the_prefix():
    async with over_http(server(), header="kb+") as client:
        assert await seen(client) == "kb+"


async def test_a_header_is_stripped():
    async with over_http(server(), header=" kb+ ") as client:
        assert await seen(client) == "kb+"


async def test_the_query_reads_a_space_as_plus():
    async with over_http(server(), query="kb+") as client:
        assert await seen(client) == "kb+"


async def test_the_header_wins_over_the_query():
    async with over_http(server(), header="kb+", query="xx+") as client:
        assert await seen(client) == "kb+"


async def test_an_empty_header_is_none():
    async with over_http(server(), header="", query="xx+") as client:
        assert await seen(client) == "xx+"


async def test_neither_is_none():
    mcp = server()
    async with over_http(mcp) as client:
        assert await seen(client) is None
    async with Client(mcp.server) as client:
        assert await seen(client) is None


def test_outside_a_request_it_is_none():
    assert prefix() is None


def test_a_background_task_keeps_the_header():
    token = _background_task_headers.set({"X-MCP-Resource-Prefix": "kb+"})
    try:
        assert prefix() == "kb+"
    finally:
        _background_task_headers.reset(token)


def warnings(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "kubed.mcp.delivery" and r.levelno == logging.WARNING
    ]


async def test_an_invalid_prefix_falls_through_warned_once_per_session(caplog):
    mcp = server()
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.delivery"):
        async with over_http(mcp, header="kb", mode="legacy") as client:
            assert await seen(client) is None
            assert await seen(client) is None
        assert len(warnings(caplog)) == 1
        assert "header X-MCP-Resource-Prefix" in warnings(caplog)[0].getMessage()
        async with over_http(mcp, header="kb", mode="legacy") as client:
            assert await seen(client) is None
        assert len(warnings(caplog)) == 2
        async with over_http(mcp, header="kb", query="xx+", mode="legacy") as client:
            assert await seen(client) == "xx+"


async def test_a_long_invalid_prefix_is_logged_cut(caplog):
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.delivery"):
        async with over_http(server(), header="x" * 1000) as client:
            assert await seen(client) is None
    (record,) = warnings(caplog)
    message = record.getMessage()
    assert repr("x" * 64) in message
    assert "x" * 65 not in message


LONGEST = "k" + "x" * 62 + "+"  # 64 characters, the most GW-3 allows
TOO_LONG = "k" + "x" * 63 + "+"  # 65, otherwise valid


def test_a_prefix_is_at_most_64_characters():
    assert len(LONGEST) == 64 and len(TOO_LONG) == 65
    assert prefixed("skill://a", LONGEST) == f"skill://{LONGEST[:-1]}/a"
    assert prefixed("prompt://a", LONGEST) == LONGEST + "prompt://a"
    with pytest.raises(ValueError):
        prefixed("skill://a", TOO_LONG)


async def test_a_longer_prefix_is_none_and_warned(caplog):
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.delivery"):
        async with over_http(server(), header=LONGEST) as client:
            assert await seen(client) == LONGEST
        assert not warnings(caplog)
        async with over_http(server(), header=TOO_LONG) as client:
            assert await seen(client) is None
    (record,) = warnings(caplog)
    assert repr(TOO_LONG[:64]) in record.getMessage()


async def test_the_kit_fixture_serves_its_plugin(tmp_path):
    async with Client(kit(tmp_path).server) as client:
        read = await client.read_resource("skill://lib/guide/SKILL.md")
        assert "# Guide" in read[0].text
        assert "lib_ask" in [p.name for p in await client.list_prompts()]
