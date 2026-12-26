"""The resolved client on the request's span (CLT-13, TEL-29)."""

from __future__ import annotations

import pytest
from gateway_server import over_http
from mcp_types import Implementation
from opentelemetry.trace import SpanKind
from plugin_server import DEMO
from test_telemetry import duration_points, served

from kubed.mcp import QuickMCP, delivery
from kubed.mcp._builtins import TelemetrySettings

pytestmark = pytest.mark.unit


@pytest.fixture
def spans(traced) -> object:
    """The session's exporter, emptied of the spans earlier tests left in it."""
    _, exporter = traced
    exporter.clear()
    return exporter


def named(name: str, version: str = "9") -> Implementation:
    return Implementation(name=name, version=version)


def server() -> QuickMCP:
    mcp = QuickMCP("t")

    @mcp.tool
    def ping() -> str:
        return "pong"

    return mcp


def server_spans(spans, method: str) -> list:
    return [
        s
        for s in spans.get_finished_spans()
        if s.kind is SpanKind.SERVER and s.name.startswith(method)
    ]


@pytest.mark.parametrize(
    ("mode", "source"), [("legacy", "session"), ("auto", "request")]
)
async def test_the_server_span_carries_the_client(spans, mode, source):
    async with over_http(server(), mode=mode, client_info=named("claude-code")) as c:
        await c.call_tool("ping")
    (span,) = server_spans(spans, "tools/call")
    got = dict(span.attributes)
    assert got["mcp.client.name"] == "claude"
    assert got["mcp.client.raw_name"] == "claude-code"
    assert got["mcp.client.version"] == "9"
    assert got["kubed.client.source"] == source


async def test_an_unnamed_client_has_only_what_it_sent(spans):
    async with over_http(server(), mode="legacy", client_info=named("my-sdk")) as c:
        await c.call_tool("ping")
    (span,) = server_spans(spans, "tools/call")
    got = dict(span.attributes)
    assert got["mcp.client.raw_name"] == "my-sdk"
    assert got["mcp.client.version"] == "9"
    assert "mcp.client.name" not in got
    assert "kubed.client.source" not in got


async def test_a_gateways_name_is_on_no_span(spans):
    async with over_http(
        server(),
        mode="legacy",
        client_info=named("agentgateway"),
        headers={"User-Agent": "claude-code/2.1"},
    ) as c:
        await c.call_tool("ping")
    for span in spans.get_finished_spans():
        assert not [v for v in span.attributes.values() if "agentgateway" in str(v)]
    (span,) = server_spans(spans, "tools/call")
    assert span.attributes["mcp.client.name"] == "claude"
    assert span.attributes["kubed.client.source"] == "user_agent"
    assert "mcp.client.raw_name" not in span.attributes


async def test_no_user_agent_or_header_is_on_a_span(spans):
    agent = "claude-code/2.1 " + "x" * 400
    async with over_http(
        server(),
        mode="legacy",
        client_info=named("claude-code"),
        headers={"User-Agent": agent, "Authorization": "Bearer s3cret"},
    ) as c:
        await c.call_tool("ping")
    allowed = {
        "mcp.client.name",
        "mcp.client.raw_name",
        "mcp.client.version",
        "kubed.client.source",
    }
    for span in server_spans(spans, "tools/call"):
        mine = {
            k for k in span.attributes if k.startswith(("mcp.client.", "kubed.client."))
        }
        assert mine <= allowed
        assert not [
            v
            for v in span.attributes.values()
            if "s3cret" in str(v) or "xxxx" in str(v)
        ]


async def test_the_initialize_and_a_resource_read_spans_carry_it_too(spans):
    mcp = server()
    mcp.add_plugin(DEMO)
    async with over_http(mcp, mode="legacy", client_info=named("claude-code")) as c:
        resources = await c.list_resources()
        skill = next(r for r in resources if str(r.uri).startswith("skill://"))
        await c.read_resource(str(skill.uri))
    initialize = server_spans(spans, "initialize")
    assert initialize
    assert initialize[0].attributes["mcp.client.name"] == "claude"
    (read,) = server_spans(spans, "resources/read")
    assert read.attributes["mcp.client.name"] == "claude"
    assert read.attributes["kubed.client.source"] == "session"


async def test_a_client_is_never_a_metric_label(metered):
    mcp = served("labelled", TelemetrySettings(otel=True))
    async with over_http(mcp, mode="legacy", client_info=named("claude-code")) as c:
        await c.call_tool("ping")
    points = duration_points(metered, "labelled")
    assert points
    for point in points:
        assert not [k for k in point.attributes if "client" in k]


def test_a_span_that_is_not_recording_costs_nothing(monkeypatch):
    from opentelemetry import trace

    from kubed.mcp.client import Client

    calls = []

    class Quiet:
        def is_recording(self) -> bool:
            return False

        def set_attribute(self, *args) -> None:
            calls.append(args)  # _tag_span swallows a raise, so record instead

    monkeypatch.setattr(trace, "get_current_span", lambda *a, **k: Quiet())
    assert delivery._tag_span(Client(name="claude", source="request")) is None
    assert calls == []


def test_a_failing_span_is_swallowed(monkeypatch):
    from opentelemetry import trace

    from kubed.mcp.client import Client

    class Broken:
        def is_recording(self) -> bool:
            return True

        def set_attribute(self, *args) -> None:
            raise RuntimeError("boom")

    monkeypatch.setattr(trace, "get_current_span", lambda *a, **k: Broken())
    assert delivery._tag_span(Client(name="claude", source="request")) is None
