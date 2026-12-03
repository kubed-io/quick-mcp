"""The three pages a server's docs are generated as: Tools, Configuration, Endpoints."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from docs_app import make
from plugin_server import DEMO

from kubed.mcp.docs import _PAGES, _pages

pytestmark = pytest.mark.unit

APP = "tests.docs_app:mcp"


async def page(name: str, mcp=None) -> str:
    return (await _pages(mcp or make(), APP))[name]


async def test_tools_lists_every_registered_tool_with_its_arguments():
    text = await page("Tools.md")
    assert "## click" in text and "## find" in text
    assert "| `selector` | `Sel` | yes |" in text
    assert "| `n` | integer | no | `1` |" in text
    assert "| `css` | string or null | no | `null` |" in text
    assert "| `ids` | list of integer or null | no | `null` |" in text
    assert text.index("## click") < text.index("## find")


async def test_tools_reads_get_tool_not_list_tools(monkeypatch):
    mcp = make()

    async def boom(*args, **kwargs):
        raise AssertionError("list_tools is shaped per caller")

    monkeypatch.setattr(mcp.server, "list_tools", boom)
    assert "## click" in await page("Tools.md", mcp)


async def test_the_resource_tools_are_listed_with_a_plugin():
    mcp = make()
    assert "## list_resources" not in await page("Tools.md", mcp)
    mcp.add_plugin(DEMO)
    text = await page("Tools.md", mcp)
    assert "## list_resources" in text and "## read_resource" in text
    assert "| `uri` | string | yes |" in text


async def test_configuration_lists_every_item_at_any_depth():
    text = await page("Configuration.md")
    assert "| `serving.port` | `PORT` | `--port` | integer | `8000` |" in text
    row = next(r for r in text.splitlines() if r.startswith("| `backend.token` |"))
    assert "| yes |" in row and "hunter2" not in text
    assert "`backend.pool.size`" in text
    assert text.index("`backend.pool` ") < text.index("`backend.pool.size`")
    assert "$schema" not in text


async def test_endpoints_lists_each_route_with_a_curl_line():
    text = await page("Endpoints.md")
    assert "## PUT /flows/{name}" in text
    assert 'curl -X PUT "$URL/flows/{name}" --json \'{"name":"string"}\'' in text
    assert "| 404 | No such flow. |" in text
    assert text.index("## Schemas") < text.index("### Flow")
    assert "Authorization" not in text  # no auth on this server


async def test_each_page_opens_with_its_source_and_command():
    pages = await _pages(make(), APP)
    assert tuple(pages) == _PAGES
    for name, source in zip(
        _PAGES,
        ("the server's tools", "the config schema", "the OpenAPI document"),
        strict=True,
    ):
        first = pages[name].splitlines()[0]
        assert "python -m kubed.mcp.docs tests.docs_app:mcp" in first
        assert f"from {source}" in first
        assert f"notes/{name.removesuffix('.md')}.notes.md" in first


async def test_the_pages_are_the_same_every_time():
    assert await _pages(make(), APP) == await _pages(make(), APP)


async def test_a_disabled_tool_is_documented_not_a_crash():
    mcp = make()
    mcp.server.disable(names={"find"})
    text = await page("Tools.md", mcp)
    assert "## find" in text and "## click" in text


async def test_docstring_backticks_are_single_and_anchors_lower_case():
    text = await page("Endpoints.md")
    assert "reports for a component whose `health()` failed" in text
    assert "``health()``" not in text
    mcp = make()

    @mcp.tool
    def Shout() -> str:
        """Say ``hi``."""
        return ""

    tools = await page("Tools.md", mcp)
    assert "(#shout)" in tools and "Say `hi`." in tools and "``" not in tools
