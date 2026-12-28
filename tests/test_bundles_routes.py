"""Which plugins a library's routes serve: libraries, names, collisions and the one
``404`` (BND-3, BND-15)."""

from __future__ import annotations

import json
import logging

from bundle_server import fetch, members
from plugin_server import DEMO, copy, write

from kubed.mcp import QuickMCP
from kubed.mcp.plugins import View


def plugin(tmp_path, folder: str, name: str, description: str = "A plugin."):
    return write(
        tmp_path / folder,
        {
            ".claude-plugin/plugin.json": json.dumps(
                {"name": name, "description": description}
            )
        },
    )


def server(*plugins, name: str = "t") -> QuickMCP:
    mcp = QuickMCP(name, config={})
    for root, namespace in plugins:
        mcp.add_plugin(root, namespace=namespace)
    mcp.serve_bundles()
    return mcp


def warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "kubed.mcp.bundles" and r.levelno == logging.WARNING
    ]


def described(response) -> str:
    return json.loads(members(response)[".claude-plugin/plugin.json"])["description"]


async def test_a_library_is_the_first_namespace_segment(tmp_path):
    mcp = server(
        (plugin(tmp_path, "a", "alpha"), "kit"),
        (plugin(tmp_path, "b", "beta"), "kit/tools"),
        (copy(tmp_path), None),
    )

    for path in (
        "/plugins/kit/alpha.zip",
        "/plugins/kit/beta.zip",
        "/plugins/t/demo.zip",
    ):
        assert (await fetch(mcp, path)).status_code == 200, path


async def test_the_first_admitted_plugin_of_a_name_is_the_bundle(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="kubed.mcp.bundles")
    mcp = server(
        (plugin(tmp_path, "a1", "alpha", "The first."), "kit"),
        (plugin(tmp_path, "a2", "alpha", "The second."), "kit/tools"),
    )

    assert described(await fetch(mcp, "/plugins/kit/alpha.zip")) == "The first."
    assert warnings(caplog) == [
        "bundles: plugin 'alpha' of 'kit/tools' is left out of library 'kit': "
        "'kit' serves that name first"
    ]
    await fetch(mcp, "/plugins/kit/alpha.zip")
    assert len(warnings(caplog)) == 1


async def test_a_collision_is_decided_among_the_admitted(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="kubed.mcp.bundles")
    mcp = server(
        (plugin(tmp_path, "a1", "alpha", "The first."), "kit"),
        (plugin(tmp_path, "a2", "alpha", "The second."), "kit/tools"),
    )
    mcp.plugin_view(lambda: View("tools", lambda p: p.namespace == "kit/tools"))

    assert described(await fetch(mcp, "/plugins/kit/alpha.zip")) == "The second."
    assert warnings(caplog) == []


async def test_a_name_that_breaks_the_rule_is_left_out(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="kubed.mcp.bundles")
    dashed = server((plugin(tmp_path, "x", "-x"), None))

    assert (await fetch(dashed, "/plugins/t/-x.zip")).status_code == 404
    assert warnings(caplog) == [
        "bundles: plugin '-x' of 't' is left out: its name breaks Claude Code's name rule"
    ]
    caplog.clear()
    underscored = server((DEMO, None), name="_t")

    assert (await fetch(underscored, "/plugins/_t/demo.zip")).status_code == 404
    assert warnings(caplog) == [
        "bundles: library '_t' is left out: its name breaks Claude Code's name rule"
    ]


async def test_every_miss_answers_the_same(tmp_path):
    mcp = server(
        (plugin(tmp_path, "a", "alpha"), "kit"),
        (plugin(tmp_path, "b", "beta"), "kit"),
        (plugin(tmp_path, "x", "x"), "gone"),
    )
    mcp.plugin_view(lambda: View("alpha", lambda p: p.name == "alpha"))

    answers = [
        await fetch(mcp, path)
        for path in (
            "/plugins/kit/beta.zip",
            "/plugins/kit/nope.zip",
            "/plugins/gone/x.zip",
            "/plugins/KIT/alpha.zip",
            "/plugins/kit/Alpha.zip",
        )
    ]

    assert {r.status_code for r in answers} == {404}
    assert {r.content for r in answers} == {b'{"error":"not_found","detail":null}'}
    heads = [{k: v for k, v in r.headers.items() if k != "date"} for r in answers]
    assert all(head == heads[0] for head in heads)


async def test_a_dotted_name_is_served(tmp_path):
    mcp = server((plugin(tmp_path, "m", "my.kit"), None))

    r = await fetch(mcp, "/plugins/t/my.kit.zip")
    assert r.status_code == 200
    assert json.loads(members(r)[".claude-plugin/plugin.json"])["name"] == "my.kit"
