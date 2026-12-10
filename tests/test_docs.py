"""The three pages a server's docs are generated as: Tools, Configuration, Endpoints."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from docs_app import Mail, make
from library_server import Jobs
from plugin_server import DEMO

from kubed.mcp import QuickMCP
from kubed.mcp.docs import _PAGES, _pages
from kubed.mcp.openapi import OpenAPI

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


async def test_tools_never_use_the_per_caller_listing(monkeypatch):
    mcp = make()

    async def boom(*args, **kwargs):
        raise AssertionError("list_tools is shaped per caller")

    monkeypatch.setattr(mcp.server, "list_tools", boom)
    assert "## click" in await page("Tools.md", mcp)


async def test_a_transform_that_hides_an_argument_is_honoured():
    from fastmcp.server.transforms import ToolTransform
    from fastmcp.tools.tool_transform import ArgTransformConfig, ToolTransformConfig

    mcp = make()
    assert "| `n` |" in await page("Tools.md", mcp)
    hide = ToolTransformConfig(
        arguments={"n": ArgTransformConfig(hide=True, default=1)}
    )
    mcp.add_transform(ToolTransform({"click": hide}))
    text = await page("Tools.md", mcp)
    assert "## click" in text and "| `selector` |" in text
    assert "| `n` |" not in text


async def test_the_resource_tools_are_listed_with_a_plugin():
    mcp = make()
    assert "## list_resources" not in await page("Tools.md", mcp)
    mcp.add_plugin(DEMO)
    text = await page("Tools.md", mcp)
    assert "## list_resources" in text and "## read_resource" in text
    assert "| `uri` | string | yes |" in text


async def test_configuration_lists_every_item_at_any_depth():
    text = await page("Configuration.md")
    assert "| `server.port` | `PORT` | `--port` | integer | `8000` |" in text
    assert "| `transport` | `TRANSPORT` | `--transport` |" in text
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
    from openapi_spec_validator import validate

    validate(await OpenAPI(make()).written())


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


# -- the command

from kubed.mcp.docs import main  # noqa: E402


def run(tmp_path, *flags, mode="--write"):
    return main(["docs_app:mcp", mode, "--wiki", str(tmp_path), *flags])


def test_write_then_check_is_clean(tmp_path):
    assert run(tmp_path) == 0
    names = {p.name for p in tmp_path.iterdir()}
    assert {"Tools.md", "Configuration.md", "Endpoints.md"} <= names
    assert run(tmp_path, mode="--check") == 0


def test_notes_follow_the_generated_part(tmp_path):
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "Tools.notes.md").write_text("Hand-written.\n")
    assert run(tmp_path) == 0
    assert (tmp_path / "Tools.md").read_text().endswith("\n---\n\nHand-written.\n")
    assert "---\n\nHand" not in (tmp_path / "Endpoints.md").read_text()
    assert run(tmp_path, mode="--check") == 0


def test_a_stale_page_is_listed_and_exits_1(tmp_path, capsys):
    run(tmp_path)
    (tmp_path / "Tools.md").write_text("edited\n")
    (tmp_path / "Endpoints.md").unlink()
    capsys.readouterr()
    assert run(tmp_path, mode="--check") == 1
    err = capsys.readouterr().err
    assert "Tools.md" in err and "Endpoints.md" in err
    assert "Configuration.md" not in err
    assert (tmp_path / "Tools.md").read_text() == "edited\n"
    assert not (tmp_path / "Endpoints.md").exists()


def test_other_wiki_pages_are_left_alone(tmp_path):
    run(tmp_path)
    (tmp_path / "Home.md").write_text("Welcome\n")
    assert run(tmp_path, mode="--check") == 0
    assert (tmp_path / "Home.md").read_text() == "Welcome\n"


def test_a_page_writer_adds_a_page(tmp_path):
    flags = ["--pages", "docs_app:extra"]
    assert run(tmp_path, *flags) == 0
    assert "/flows/{name}" in (tmp_path / "Actions.md").read_text()
    assert run(tmp_path, *flags, mode="--check") == 0
    assert run(tmp_path, mode="--check") == 0  # the page is just another file


def test_a_page_written_twice_is_exit_2(tmp_path, capsys):
    flags = ["--pages", "docs_app:clash"]
    assert run(tmp_path, *flags) == 2
    assert "kubed.mcp.docs: page Tools.md is written twice" in capsys.readouterr().err
    flags = ["--pages", "docs_app:extra", "--pages", "docs_app:other"]
    assert run(tmp_path, *flags) == 2
    assert "page Actions.md is written twice" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_a_writer_that_raises_is_named_by_type(tmp_path, capsys):
    assert run(tmp_path, "--pages", "docs_app:broken") == 2
    err = capsys.readouterr().err
    assert "raised RuntimeError" in err and "secret detail" not in err


def test_a_missing_writer_or_app_is_exit_2(tmp_path, capsys):
    assert run(tmp_path, "--pages", "docs_app:nope") == 2
    assert "kubed.mcp.docs: docs_app:nope is not a page writer" in (
        capsys.readouterr().err
    )
    assert main(["nope:mcp", "--write", "--wiki", str(tmp_path)]) == 2
    assert capsys.readouterr().err.startswith("kubed.mcp.docs: nope:mcp is not")


def test_a_writer_page_opens_with_its_source_and_ends_in_a_newline(tmp_path):
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "Bare.notes.md").write_text("Mine.\n")
    assert run(tmp_path, "--pages", "docs_app:extra") == 0
    first = (tmp_path / "Actions.md").read_text().splitlines()[0]
    assert "from page writer docs_app:extra" in first
    assert run(tmp_path, "--pages", "docs_app:bare") == 0
    text = (tmp_path / "Bare.md").read_text()
    assert text.endswith("last line\n\n---\n\nMine.\n"), text


def test_page_names_clash_whatever_their_case(tmp_path, capsys):
    assert run(tmp_path, "--pages", "docs_app:lower") == 2
    assert "tools.md" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_a_writer_module_missing_below_a_dotted_prefix_is_not_a_page_writer(
    tmp_path, capsys
):
    assert run(tmp_path, "--pages", "kubed.nope.mod:w") == 2
    assert "kubed.nope.mod:w is not a page writer" in capsys.readouterr().err


async def test_resources_page_only_with_a_library():
    assert tuple(await _pages(make(), APP)) == _PAGES
    pages = await _pages(make(libraries=True), APP)
    assert tuple(pages) == (
        "Tools.md",
        "Resources.md",
        "Configuration.md",
        "Endpoints.md",
    )
    first = pages["Resources.md"].splitlines()[0]
    assert "from the server's resource libraries" in first


async def test_resources_page_shows_every_node():
    text = await page("Resources.md", make(libraries=True))
    who = f"{Mail.__module__}.Mail"
    want = f"""# Resources

Each collection is a folder: read its `_index.md` to list it, or its `_index.json`.

| Scheme | Library | Description |
| --- | --- | --- |
| [`mail://`](#mail) | `{who}` | The mail. |
| [`bare://`](#bare) | `{Mail.__module__}.Bare` |  |

## mail://

The mail.

Read it all.

| Address | Kind | Media type | Description |
| --- | --- | --- | --- |
| `mail://inbox` | collection | `inode/directory` | The mail. |
| `mail://inbox/{{message_id}}` | item | `application/json` | One message. |
| `mail://inbox/_next` | special, unlisted |  | Takes the next one. |

## bare://

| Address | Kind | Media type | Description |
| --- | --- | --- | --- |
| `bare://x/{{y}}` | item |  |  |
"""
    assert want in text


async def test_a_waiting_items_address_is_written_with_wait():
    mcp = QuickMCP("docs", environ={}, distribution=None)
    mcp.add_library(Jobs())
    text = await page("Resources.md", mcp)
    assert "| `jobs://jobs/{job_id}{?wait}` | item |" in text
    assert "| `jobs://current{?wait}` | item |" in text
    assert "| `jobs://jobs/{job_id}/log` | item |" in text


async def test_an_inherited_docstring_is_not_the_librarys():
    text = await page("Resources.md", make(libraries=True))
    assert f"| [`bare://`](#bare) | `{Mail.__module__}.Bare` |  |" in text
    assert "Base of a resource library" not in text


async def test_the_resource_tools_are_listed_with_a_library():
    text = await page("Tools.md", make(libraries=True))
    assert "## list_resources" in text and "## read_resource" in text
    assert "## list_resources" not in await page("Tools.md")


def test_a_writer_may_not_write_resources_md_beside_a_library(tmp_path, capsys):
    flags = ["--pages", "docs_app:resources"]
    argv = ["docs_app:with_libraries", "--write", "--wiki", str(tmp_path)]
    assert main([*argv, *flags]) == 2
    assert "page Resources.md is written twice" in capsys.readouterr().err
    assert run(tmp_path, *flags) == 0
    assert (tmp_path / "Resources.md").read_text().endswith("\nx\n")


def test_a_stale_resources_page_is_listed(tmp_path, capsys):
    argv = ["docs_app:with_libraries", "--wiki", str(tmp_path)]
    assert main([*argv, "--write"]) == 0
    (tmp_path / "Resources.md").write_text("edited\n")
    capsys.readouterr()
    assert main([*argv, "--check"]) == 1
    assert "Resources.md" in capsys.readouterr().err


def test_an_anchor_keeps_no_punctuation_of_a_scheme():
    from kubed.mcp.docs import _anchor

    assert _anchor("a+b.c") == "abc"


# -- what a page reaches: list items, every union member, operation parameters (#171)


def written(tmp_path, name: str) -> str:
    assert run(tmp_path) == 0
    return (tmp_path / name).read_text()


def row(text: str, item: str) -> str:
    return next(r for r in text.splitlines() if r.startswith(f"| {item} |"))


def test_configuration_lists_the_fields_of_a_lists_items(tmp_path):
    text = written(tmp_path, "Configuration.md")
    assert "| list of `Hook` |" in row(text, "`backend.hooks`")
    assert row(text, "`backend.hooks[].name`").endswith(
        "| string |  |  | The hook's name. |"
    )
    assert '| `"https://example.com/hook"` |' in row(text, "`backend.hooks[].url`")
    assert text.index("`backend.hooks` ") < text.index("`backend.hooks[].name`")


def test_configuration_lists_the_fields_of_a_maps_values(tmp_path):
    text = written(tmp_path, "Configuration.md")
    assert "| map of `Hook` |" in row(text, "`backend.named`")
    assert "The hook's name." in row(text, "`backend.named.*.name`")
    assert row(text, "`backend.named.*.url`")


def test_configuration_lists_every_member_of_a_union(tmp_path):
    text = written(tmp_path, "Configuration.md")
    assert "| `Local` or `Remote` |" in row(text, "`backend.store`")
    assert '| `"/var/lib/docs"` |' in row(text, "`backend.store.path` (`Local`)")
    assert "The host." in row(text, "`backend.store.host` (`Remote`)")
    assert row(text, "`backend.store.kind` (`Local`)")
    assert row(text, "`backend.store.kind` (`Remote`)")
    # a discriminated union, as a list's items
    assert "The host." in row(text, "`backend.stores[].host` (`Remote`)")
    assert row(text, "`backend.stores[].path` (`Local`)")


def test_configuration_names_no_model_for_a_lone_one(tmp_path):
    text = written(tmp_path, "Configuration.md")
    assert "(`Pool`)" not in text and "(`Hook`)" not in text
    assert row(text, "`backend.pool.size`")


def test_endpoints_list_each_operations_parameters(tmp_path):
    text = written(tmp_path, "Endpoints.md")
    get = text[text.index("## GET /flows") : text.index("## PUT /flows/{name}")]
    want = """| Parameter | In | Type | Required | Description |
| --- | --- | --- | --- | --- |
| `Api-Version` | header | string | yes | The API version. |
| `status` | query | string | no | Only the flows in this state. |
"""
    assert want in get
    put = text[text.index("## PUT /flows/{name}") : text.index("## Schemas")]
    assert "| `name` | path | string | yes |  |" in put
    assert "## GET /health" in text
    health = text[text.index("## GET /health") :]
    assert "| Parameter |" not in health[: health.index("| Code |")]


def test_a_curl_line_sends_each_required_parameter(tmp_path):
    text = written(tmp_path, "Endpoints.md")
    assert 'curl -X GET "$URL/flows" -H "Api-Version: 1"\n' in text
    assert "status=" not in text


async def test_a_required_query_parameter_is_in_the_curl_url_and_a_header_is_quoted():
    from kubed.mcp.openapi import Param

    mcp = make()

    @mcp.route(
        "GET",
        "/jobs",
        parameters=[
            Param("limit", schema=int, required=True),
            Param(
                "state", schema={"type": "string", "default": "open now"}, required=True
            ),
            Param("Tag", in_="header", schema={"const": 'a "$b"'}, required=True),
        ],
    )
    async def list_jobs(request):
        """List the jobs."""

    text = await page("Endpoints.md", mcp)
    assert (
        'curl -X GET "$URL/jobs?limit=0&state=open%20now" -H "Tag: a \\"\\$b\\""'
        in text
    )


async def test_tools_expand_a_model_argument_into_its_fields():
    text = await page("Tools.md")
    assert "| `selector` | `Sel` | yes |" in text
    # a model, a list's items, a map's values
    assert "| `target.css` | string | yes |" in text
    assert "| `flows[].name` | string | yes |" in text
    assert "| `flows[].steps` | list of string | no | `[]` |" in text
    assert "| `saved.*.name` | string | yes |" in text
    # every member of a union is named, as a field and as list items
    assert (
        '| `store.path` (`Local`) | string | no | `"/var/lib/docs"` | The folder. |'
        in text
    )
    assert "| `store.host` (`Remote`) | string | yes |" in text
    assert "| `stores[].host` (`Remote`) | string | yes |" in text
    assert "| `stores[].path` (`Local`) |" in text
    # one model names no member
    assert "| `target.css` (" not in text
