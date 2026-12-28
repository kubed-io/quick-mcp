"""The three pages a server's docs are generated as: Tools, Configuration, Endpoints."""

from __future__ import annotations

import asyncio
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


async def test_tools_page_shows_the_servers_words():
    mcp = make()
    mcp.add_plugin(DEMO)
    mcp.describe_resource_tools(
        read_resource="Read it.", list_resources=lambda d: "Listed."
    )
    text = await page("Tools.md", mcp)
    read = text.split("## read_resource", 1)[1].split("\n## ", 1)[0]
    listed = text.split("## list_resources", 1)[1].split("\n## ", 1)[0]
    assert "Read it." in read and "Listed." in listed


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
    # Flow's name has no value to send, so the line sends no body (#232)
    assert 'curl -X PUT "$URL/flows/string"\n' in text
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


# -- curl lines that run (#232)

import re  # noqa: E402
import shlex  # noqa: E402
from typing import Literal  # noqa: E402

from fastmcp.server.auth.providers.jwt import StaticTokenVerifier  # noqa: E402
from pydantic import BaseModel, ConfigDict  # noqa: E402
from pydantic import Field as Described  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from kubed.mcp.openapi import Param  # noqa: E402


class Job(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"name": "nightly", "every": 5}]}
    )

    name: str
    every: int = 1


class Step(BaseModel):
    kind: Literal["shell"]
    run: str = Described(examples=["echo 'done'"])


class Task(BaseModel):
    version: Literal["1"]
    level: Literal["low", "high"]
    name: str = Described(examples=["build"])
    step: Step
    note: str | None = None


def jobs_server(environ=None, auth=None) -> QuickMCP:
    mcp = QuickMCP("jobs", environ=environ or {}, distribution=None)
    mcp.auth = auth

    @mcp.route("POST", "/jobs", body=Job, response=Job)
    async def add_job(request: Request) -> JSONResponse:
        """Add a job."""
        return JSONResponse(Job.model_validate(await request.json()).model_dump())

    @mcp.route(
        "POST",
        "/tasks/{task_id:int}/{slot}",
        body=Task,
        parameters=[
            Param(
                "mode",
                schema={"type": "string", "enum": ["dry", "real"]},
                required=True,
            ),
            Param(
                "Trace",
                in_="header",
                schema={"type": "string", "default": "on"},
                required=True,
            ),
        ],
    )
    async def run_task(request: Request) -> JSONResponse:
        """Run a task."""
        task = Task.model_validate(await request.json())
        return JSONResponse(
            {
                "task": task.model_dump(exclude_none=True),
                "path": dict(request.path_params),
                "mode": request.query_params["mode"],
                "trace": request.headers["trace"],
            }
        )

    return mcp


def curl_line(text: str, heading: str) -> str:
    section = text[text.index(f"## {heading}\n") :]
    return next(line for line in section.splitlines() if line.startswith("curl "))


def sent(client: TestClient, text: str, heading: str):
    """The request the page's curl line under ``heading`` makes, sent to ``client``."""
    url = re.search(r"^export URL=(\S+)$", text, re.M)[1]
    line = curl_line(text, heading).replace("$URL", url)
    words = shlex.split(line)
    assert words[:2] == ["curl", "-X"]
    flags = dict(zip(words[4::2], words[5::2], strict=True))
    headers = dict(
        words[i + 1].split(": ", 1) for i, w in enumerate(words) if w == "-H"
    )
    body = flags.get("--json")
    if body is not None:
        headers["Content-Type"] = "application/json"
    return client.request(words[2], words[3], headers=headers, content=body)


async def test_the_endpoints_page_opens_by_setting_url():
    text = await page("Endpoints.md")
    assert text.split("\n", 2)[2].startswith(
        "# Endpoints\n\n```sh\nexport URL=http://localhost:8000\n```\n"
    )
    assert "TOKEN" not in text  # no route needs auth


async def test_url_is_the_servers_port_and_its_first_relative_server_url():
    mcp = jobs_server(environ={"PORT": "9000"})
    mcp.openapi_servers(
        [
            {"url": "https://example.com/v1"},
            {"url": "//example.com/v2"},
            {"url": "/api/"},
            {"url": "/other"},
        ]
    )
    assert "\nexport URL=http://localhost:9000/api\n" in await page("Endpoints.md", mcp)


async def test_token_is_set_only_when_a_route_needs_auth():
    verifier = StaticTokenVerifier(tokens={"t": {"client_id": "c", "scopes": []}})
    text = await page("Endpoints.md", jobs_server(auth=verifier))
    assert "\nexport URL=http://localhost:8000\nexport TOKEN=" in text
    assert '-H "Authorization: Bearer $TOKEN"' in curl_line(text, "POST /jobs")
    opened = QuickMCP("open", environ={}, distribution=None)
    opened.auth = verifier
    opened.route("GET", "/ping", public=True)(lambda request: JSONResponse({}))
    assert "TOKEN" not in await page("Endpoints.md", opened)


async def test_a_body_is_the_models_example_or_each_required_fields_value():
    text = await page("Endpoints.md", jobs_server())
    assert curl_line(text, "POST /jobs") == (
        'curl -X POST "$URL/jobs" --json \'{"every":5,"name":"nightly"}\''
    )
    # const, first enum value, first example, a nested model's own; never `note`;
    # a quote in a value closes and reopens the single-quoted word
    assert curl_line(text, "POST /tasks/{task_id}/{slot}").endswith(
        r"""--json '{"version":"1","level":"low","name":"build","""
        r""""step":{"kind":"shell","run":"echo '\''done'\''"}}'"""
    )


async def test_a_body_with_a_required_field_without_a_value_is_left_out():
    text = await page("Endpoints.md")
    assert curl_line(text, "PUT /flows/{name}") == 'curl -X PUT "$URL/flows/string"'
    assert "--json" not in text


async def test_path_parameters_are_filled_never_left_for_curl_to_glob():
    text = await page("Endpoints.md", jobs_server())
    line = curl_line(text, "POST /tasks/{task_id}/{slot}")
    assert line.startswith(
        'curl -X POST "$URL/tasks/0/string?mode=dry" -H "Trace: on" --json '
    )
    for line in text.splitlines():
        if line.startswith("curl "):
            assert "{" not in line.split("--json")[0], line


def test_each_written_line_is_accepted_by_its_server():
    mcp = jobs_server()
    text = asyncio.run(page("Endpoints.md", mcp))
    with TestClient(mcp.server.http_app()) as client:
        job = sent(client, text, "POST /jobs")
        assert job.status_code == 200, job.text
        assert job.json() == {"name": "nightly", "every": 5}
        task = sent(client, text, "POST /tasks/{task_id}/{slot}")
        assert task.status_code == 200, task.text
        assert task.json() == {
            "task": {
                "version": "1",
                "level": "low",
                "name": "build",
                "step": {"kind": "shell", "run": "echo 'done'"},
            },
            "path": {"task_id": 0, "slot": "string"},
            "mode": "dry",
            "trace": "on",
        }
