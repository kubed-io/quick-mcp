"""An agent's ``skills`` in ``_meta["io.kubed/agent"]`` (PLUG-33): its own plugin's
skills by name, and ``<plugin>:<skill>`` among the plugins each build admits."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastmcp import Client
from gateway_server import over_http
from plugin_server import skill, write
from skill_server import read_directory, request

from kubed.mcp import QuickMCP
from kubed.mcp.agents import META_KEY
from kubed.mcp.plugins import View, to_mcp_form

pytestmark = pytest.mark.unit

EDITOR = "skill://drawio/editor/SKILL.md"
BPMN = "skill://modeling/bpmn/SKILL.md"
NAMES = [
    "editor",  # its own plugin's skill
    "modeling:bpmn",  # another plugin's
    "drawio:editor",  # its own, qualified
    "bpmn",  # another plugin's, unqualified: not its own
    "ghost:x",  # no such plugin
    "modeling:ghost",  # no such skill
    "/modeling:bpmn",  # a command, not a skill
    "modeling:uml/references/x.md",  # a file of another plugin's skill, not a skill
]


def plugins(tmp_path: Path) -> list[tuple[Path, str]]:
    """``drawio``, whose agent names skills of its own and of ``modeling``, and
    ``modeling``, each by manifest under a namespace of its own name."""
    listed = "".join(f"- {name}\n" for name in NAMES)
    drawio = write(
        tmp_path / "drawio",
        {
            ".claude-plugin/plugin.json": json.dumps({"name": "drawio"}),
            "skills/editor/SKILL.md": skill("editor"),
            "agents/diagrammer.md": (
                f"---\nname: diagrammer\ndescription: Draws.\nskills:\n{listed}---\n"
                "Load modeling:bpmn first.\n"
            ),
        },
    )
    modeling = write(
        tmp_path / "modeling",
        {
            ".claude-plugin/plugin.json": json.dumps({"name": "modeling"}),
            "skills/bpmn/SKILL.md": skill("bpmn"),
            "skills/uml/SKILL.md": skill("uml"),
            "skills/uml/references/x.md": "# x\n",
        },
    )
    return [(drawio, "drawio"), (modeling, "modeling")]


def scoped(tmp_path: Path) -> tuple[QuickMCP, dict]:
    """The two plugins, served to a view whose key is ``scope["now"]``: ``all`` admits
    both, any other key only the plugin of that name."""
    mcp = QuickMCP("t")
    for root, namespace in plugins(tmp_path):
        mcp.add_plugin(root, namespace=namespace)
    scope = {"now": "all"}

    def view() -> View:
        key = scope["now"]
        return View(key, lambda plugin: key in ("all", plugin.name))

    mcp.plugin_view(view)
    return mcp, scope


async def skills_of(client: Client) -> tuple[dict, dict]:
    """The diagrammer's ``skills`` from ``agents/get``, and from its row in
    ``resources/directory/read`` (PLUG-70)."""
    detail = await request(client, "agents/get", name="drawio_diagrammer")
    (row,) = (await read_directory(client, uri="agent://drawio"))["resources"]
    return detail["_meta"][META_KEY]["skills"], row["_meta"][META_KEY]["skills"]


REWRITERS = {"as-read": None, "to_mcp_form": to_mcp_form}


@pytest.mark.parametrize("rewriter", REWRITERS.values(), ids=REWRITERS.keys())
async def test_another_admitted_plugins_skill_resolves_by_its_qualified_name(
    tmp_path, rewriter
):
    mcp, _ = scoped(tmp_path)
    if rewriter is not None:
        mcp.add_rewriter(rewriter)
    async with Client(mcp.server) as client:
        got, row = await skills_of(client)
    assert got == {"editor": EDITOR, "modeling:bpmn": BPMN, "drawio:editor": EDITOR}
    assert row == got


@pytest.mark.parametrize("rewriter", REWRITERS.values(), ids=REWRITERS.keys())
async def test_a_plugin_the_build_does_not_admit_resolves_nothing(tmp_path, rewriter):
    mcp, scope = scoped(tmp_path)
    if rewriter is not None:
        mcp.add_rewriter(rewriter)
    async with Client(mcp.server) as client:
        scope["now"] = "drawio"
        alone, alone_row = await skills_of(client)
        scope["now"] = "all"
        both, _ = await skills_of(client)
    assert alone == {"editor": EDITOR, "drawio:editor": EDITOR}
    assert alone_row == alone
    assert both["modeling:bpmn"] == BPMN


@pytest.mark.parametrize("rewriter", REWRITERS.values(), ids=REWRITERS.keys())
async def test_a_deep_name_resolves_nothing(tmp_path, rewriter):
    """``<plugin>:<skill>/<path>`` names a file in a skill, not a skill: the agent
    gets nothing for it, never the skill's ``SKILL.md``."""
    mcp, _ = scoped(tmp_path)
    if rewriter is not None:
        mcp.add_rewriter(rewriter)
    async with Client(mcp.server) as client:
        got, row = await skills_of(client)
    assert "modeling:uml/references/x.md" not in got
    assert "skill://modeling/uml/SKILL.md" not in got.values()
    assert row == got


async def test_a_rewriter_that_changes_the_names_does_not_change_what_resolves(
    tmp_path,
):
    """The names are read from the agent file as read: ``to_mcp_form`` writes
    ``modeling:bpmn`` in the frontmatter as an address, and it still resolves."""
    mcp, _ = scoped(tmp_path)
    mcp.add_rewriter(to_mcp_form)
    async with Client(mcp.server) as client:
        detail = await request(client, "agents/get", name="drawio_diagrammer")
    meta = detail["_meta"][META_KEY]
    assert BPMN in meta["frontmatter"]["skills"]
    assert meta["skills"]["modeling:bpmn"] == BPMN
    assert detail["instructions"] == f"Load {BPMN} first."


async def test_a_qualified_name_is_never_prefixed(tmp_path):  # GW-8
    mcp, _ = scoped(tmp_path)
    async with over_http(mcp, header="kb+") as client:
        got, row = await skills_of(client)
    assert got == {"editor": EDITOR, "modeling:bpmn": BPMN, "drawio:editor": EDITOR}
    assert row == got
