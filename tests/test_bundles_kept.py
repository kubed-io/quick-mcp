"""Archives kept with their build, and a failure kept nowhere (BND-15, BND-16)."""

from __future__ import annotations

import json
import logging
import time
from contextlib import asynccontextmanager

import anyio
import pytest
from bundle_server import fetch, kit_server, members
from fastmcp.utilities.tests import asgi_server
from mcp.shared.exceptions import MCPError
from plugin_server import command_md, skill, write

from kubed.mcp._bundles import forms
from kubed.mcp.plugins import View

FILES = {"skills/s/SKILL.md": skill("s"), "commands/db/migrate.md": command_md()}
ZIP = "/plugins/kit/kit.zip"
INTERNAL = {"error": "internal", "detail": None}


class Counting:
    """Claude Code's form, counting its calls, slow enough for a second request to
    arrive during one, and raising while ``failing`` is set."""

    def __init__(self, form):
        self.name = form.name
        self.form = form
        self.calls = 0
        self.failing = False

    def members(self, contents):
        self.calls += 1
        time.sleep(0.2)
        if self.failing:
            raise RuntimeError("the form broke")
        return self.form.members(contents)


@pytest.fixture
def counting(monkeypatch):
    form = Counting(forms.FORMS[forms.CLAUDE])
    monkeypatch.setitem(forms.FORMS, forms.CLAUDE, form)
    return form


@asynccontextmanager
async def serving(mcp):
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        yield http


async def together(http, path):
    """Two ``GET``s of ``path`` in flight at once."""
    answers = []

    async def get():
        answers.append(await http.get(path))

    async with anyio.create_task_group() as group:
        group.start_soon(get)
        group.start_soon(get)
    return answers


def errors(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "kubed.mcp.bundles" and r.levelno == logging.ERROR
    ]


async def test_an_archive_is_made_once_per_build(tmp_path, counting):
    mcp = kit_server(tmp_path, FILES)

    async with serving(mcp) as http:
        first = await http.get(ZIP)
        second = await http.get(ZIP)

    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    assert counting.calls == 1


async def test_two_requests_at_once_share_one_archive(tmp_path, counting):
    mcp = kit_server(tmp_path, FILES)

    async with serving(mcp) as http:
        first, second = await together(http, ZIP)

    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    assert counting.calls == 1


async def test_an_archive_dropped_with_its_build_is_rebuilt_the_same(
    tmp_path, counting
):
    mcp = kit_server(tmp_path, FILES)

    def view():
        return View("all", lambda plugin: True)

    mcp.plugin_view(view)
    async with serving(mcp) as http:
        first = await http.get(ZIP)
        mcp.plugin_view(view)  # drops the memo, so the build and what it keeps
        second = await http.get(ZIP)

    assert counting.calls == 2
    assert first.content == second.content


async def test_a_failed_item_fails_the_archive(tmp_path, caplog):
    mcp = kit_server(tmp_path, FILES)
    other = write(
        tmp_path / "beta",
        {
            ".claude-plugin/plugin.json": json.dumps({"name": "beta"}),
            "skills/b/SKILL.md": skill("b"),
        },
    )
    mcp.add_plugin(other, namespace="kit")

    def rewriter(site, text):
        if site.path == "commands/db/migrate.md":
            raise RuntimeError("no")
        return text

    mcp.add_rewriter(rewriter)

    async with serving(mcp) as http:
        failed = await http.get(ZIP)
        fine = await http.get("/plugins/kit/beta.zip")

    assert failed.status_code == 500
    assert failed.json() == INTERNAL
    assert "kit" not in failed.text and "migrate" not in failed.text
    assert fine.status_code == 200
    [logged] = errors(caplog)
    assert "kit/kit.zip" in logged and "commands/db/migrate.md" in logged


async def test_a_rewriters_failure_lasts_as_long_as_its_build(tmp_path, caplog):
    mcp = kit_server(tmp_path, FILES)
    raised = []

    def rewriter(site, text):
        if not raised:
            raised.append(site.path)
            raise RuntimeError("not yet")
        return text

    def view():
        return View("all", lambda plugin: True)

    mcp.add_rewriter(rewriter)
    mcp.plugin_view(view)
    async with serving(mcp) as http:
        failed = [await http.get(ZIP) for _ in range(3)]
        logged = errors(caplog)
        mcp.plugin_view(view)  # drops the memo, so the build that lacks the file
        again = await http.get(ZIP)

    assert [(r.status_code, r.json()) for r in failed] == [(500, INTERNAL)] * 3
    assert len(logged) == 1
    assert "kit/kit.zip" in logged[0] and raised == ["skills/s/SKILL.md"]
    assert again.status_code == 200
    assert "skills/s/SKILL.md" in members(again)


@pytest.mark.parametrize(
    "error",
    [MCPError(code=-32001, message="kit is hidden"), RuntimeError("kit is hidden")],
    ids=["MCPError", "RuntimeError"],
)
async def test_a_failed_view_names_nothing_and_is_logged_once(tmp_path, caplog, error):
    mcp = kit_server(tmp_path, FILES)

    def view():
        raise error

    mcp.plugin_view(view)
    r = await fetch(mcp, ZIP)

    assert r.status_code == 500
    assert r.json() == INTERNAL
    assert "kit" not in r.text
    [logged] = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert "kit is hidden" in logged


async def test_one_name_in_two_libraries_is_two_archives(tmp_path):
    mcp = kit_server(tmp_path, FILES)
    other = write(
        tmp_path / "other",
        {
            ".claude-plugin/plugin.json": json.dumps({"name": "kit"}),
            "skills/o/SKILL.md": skill("o"),
        },
    )
    mcp.add_plugin(other, namespace="other")

    async with serving(mcp) as http:
        first = await http.get(ZIP)
        second = await http.get("/plugins/other/kit.zip")

    assert "skills/s/SKILL.md" in members(first)
    assert "skills/o/SKILL.md" in members(second)
    assert "skills/s/SKILL.md" not in members(second)


async def test_a_failure_is_not_kept(tmp_path, counting, caplog):
    mcp = kit_server(tmp_path, FILES)
    counting.failing = True

    async with serving(mcp) as http:
        failed = await together(http, ZIP)
        calls = counting.calls
        counting.failing = False
        again = await http.get(ZIP)

    assert [(r.status_code, r.json()) for r in failed] == [(500, INTERNAL)] * 2
    assert calls == 1
    assert again.status_code == 200
    [logged] = errors(caplog)
    assert "kit/kit.zip" in logged and "the form broke" in logged
