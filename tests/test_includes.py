"""`@` includes: a line `@${CLAUDE_PLUGIN_ROOT}/<path>` or `@${CLAUDE_SKILL_DIR}/<path>`
in a SKILL.md or command body is the file's text, inlined when the plugin is read
(PLUG-87)."""

from __future__ import annotations

import hashlib
import logging

import pytest
from fastmcp import Client
from plugin_server import ENTRY, GUIDE, copy, served
from skill_server import BOTH, request

from kubed.mcp.plugins import to_mcp_form

pytestmark = pytest.mark.unit

ROOT = "@${CLAUDE_PLUGIN_ROOT}"
SKILL_DIR = "@${CLAUDE_SKILL_DIR}"
BRIEF = "Shared brief.\nSecond line.\n"
HEAD = "---\nname: demo-guide\ndescription: The demo guide.\n---\n\n"


def guide(body: str) -> dict[str, str]:
    """The demo skill's SKILL.md with ``body``, and a shared brief beside the skills."""
    return {"skills/demo-guide/SKILL.md": HEAD + body, "shared/brief.md": BRIEF}


def command(body: str) -> dict[str, str]:
    return {
        "commands/brief.md": f"---\ndescription: Brief.\n---\n{body}",
        "shared/brief.md": BRIEF,
    }


async def read(mcp, uri: str = ENTRY) -> str:
    async with Client(mcp.server) as client:
        return (await client.read_resource(uri))[0].text


async def test_a_plugin_root_include_is_inlined_in_a_skill(tmp_path):
    files = guide(f"Before.\n{ROOT}/shared/brief.md\nAfter.\n")
    mcp = served((copy(tmp_path, files=files), None))
    assert await read(mcp) == HEAD + "Before.\nShared brief.\nSecond line.\nAfter.\n"


async def test_a_skill_dir_include_is_inlined_in_a_skill(tmp_path):
    files = guide(f"{SKILL_DIR}/references/GUIDE.md\n")
    mcp = served((copy(tmp_path, files=files), None))
    assert await read(mcp) == HEAD + "# The guide\n\nEverything a test needs to know.\n"


async def test_a_skill_dir_include_may_climb_inside_the_plugin(tmp_path):
    files = guide(f"{SKILL_DIR}/../../shared/brief.md\n")
    mcp = served((copy(tmp_path, files=files), None))
    assert await read(mcp) == HEAD + BRIEF


async def test_the_skill_is_listed_with_the_inlined_bytes(tmp_path):
    root = copy(tmp_path, files=guide(f"{ROOT}/shared/brief.md\n"))
    mcp = served((root, None), config=BOTH)
    async with Client(mcp.server) as client:
        entry = (await request(client, "skills/list"))["skills"][0]
        data = (await client.read_resource(ENTRY))[0].text.encode()
    row = next(r for r in entry["resources"] if r["uri"] == ENTRY)
    assert data == (HEAD + BRIEF).encode()
    assert row["size"] == len(data)
    assert row["digest"] == f"sha256:{hashlib.sha256(data).hexdigest()}"


async def test_a_command_body_include_is_inlined(tmp_path):
    mcp = served(
        (copy(tmp_path, files=command(f"{ROOT}/shared/brief.md\nGo.\n")), None)
    )
    async with Client(mcp.server) as client:
        rendered = await client.get_prompt("brief")
        file = (await client.read_resource("prompt://t/brief.md"))[0].text
    assert rendered.messages[0].content.text == BRIEF + "Go.\n"
    assert file == "---\ndescription: Brief.\n---\n" + BRIEF + "Go.\n"


async def test_the_file_is_read_with_the_plugin_not_on_a_read(tmp_path):
    root = copy(tmp_path, files=command(f"{ROOT}/shared/brief.md\n"))
    mcp = served((root, None))
    (root / "shared/brief.md").write_text("Changed.\n", encoding="utf-8")
    async with Client(mcp.server) as client:
        rendered = await client.get_prompt("brief")
    assert rendered.messages[0].content.text == BRIEF


async def test_a_nested_include_is_not_inlined(tmp_path):
    files = guide(f"{ROOT}/shared/outer.md\n")
    files["shared/outer.md"] = f"Outer.\n{ROOT}/shared/brief.md\n"
    mcp = served((copy(tmp_path, files=files), None))
    assert await read(mcp) == HEAD + f"Outer.\n{ROOT}/shared/brief.md\n"


async def test_an_include_of_itself_is_inlined_once(tmp_path):
    files = guide(f"{SKILL_DIR}/SKILL.md\n")
    mcp = served((copy(tmp_path, files=files), None))
    assert await read(mcp) == HEAD + HEAD + f"{SKILL_DIR}/SKILL.md\n"


@pytest.mark.parametrize(
    "line",
    [
        f"{ROOT}/shared/missing.md",
        f"{ROOT}/../outside.md",  # leaves the plugin root
        f"{ROOT}/shared/link.md",  # a symlink out of it
        f"{ROOT}/shared",  # a folder
        f"{ROOT}/shared/latin.md",  # not UTF-8
    ],
)
async def test_a_file_that_cannot_be_inlined_stays_and_is_logged_once(
    tmp_path, caplog, line
):
    (tmp_path / "outside.md").write_text("Secret.\n", encoding="utf-8")
    root = copy(tmp_path, files=guide(f"{line}\n"))
    (root / "shared/link.md").symlink_to(tmp_path / "outside.md")
    (root / "shared/latin.md").write_bytes("café\n".encode("latin-1"))
    with caplog.at_level(logging.WARNING, logger="kubed.mcp"):
        mcp = served((root, None))
        mcp.add_rewriter(lambda site, text: text)  # a second build
        assert await read(mcp) == HEAD + f"{line}\n"
    logged = [r.getMessage() for r in caplog.records if line in r.getMessage()]
    assert len(logged) == 1
    assert "demo" in logged[0] and "skills/demo-guide/SKILL.md" in logged[0]


@pytest.mark.parametrize(
    "body",
    [
        f"```\n{ROOT}/shared/brief.md\n```\n",
        f"~~~markdown\n{ROOT}/shared/brief.md\n~~~\n",
        f"````\n```\n{ROOT}/shared/brief.md\n```\n````\n",  # a fence inside a longer one
        f"```\n{ROOT}/shared/brief.md\n",  # a fence never closed runs to the end
        f"`{ROOT}/shared/brief.md`\n",  # inline code
        f"See {ROOT}/shared/brief.md here.\n",  # not a line of its own
        "@shared/brief.md\n",  # a bare path is the client's
        "@${OTHER}/shared/brief.md\n",
        f"{ROOT}/shared/brief.md and more\n",
    ],
)
async def test_what_is_not_an_include_line_stays_as_written(tmp_path, body):
    mcp = served((copy(tmp_path, files=guide(body)), None))
    assert await read(mcp) == HEAD + body


async def test_a_fence_closes_and_the_next_line_is_inlined(tmp_path):
    body = f"```\nx\n```\n  {ROOT}/shared/brief.md  \n"
    mcp = served((copy(tmp_path, files=guide(body)), None))
    assert await read(mcp) == HEAD + "```\nx\n```\n" + BRIEF


async def test_the_frontmatter_is_not_inlined(tmp_path):
    text = (
        "---\nname: demo-guide\ndescription: |\n"
        f"  The demo guide.\n  {ROOT}/shared/brief.md\n---\n\nBody.\n"
    )
    files = {"skills/demo-guide/SKILL.md": text, "shared/brief.md": BRIEF}
    mcp = served((copy(tmp_path, files=files), None))
    assert await read(mcp) == text


async def test_the_skill_dir_names_nothing_in_a_command(tmp_path):
    body = f"{SKILL_DIR}/brief.md\n"
    mcp = served((copy(tmp_path, files=command(body)), None))
    async with Client(mcp.server) as client:
        rendered = await client.get_prompt("brief")
    assert rendered.messages[0].content.text == body


async def test_agents_references_and_rules_are_served_as_written(tmp_path):
    line = f"{ROOT}/shared/brief.md\n"
    files = {
        "shared/brief.md": BRIEF,
        "agents/helper.md": "---\nname: helper\ndescription: Helps.\n---\n" + line,
        "skills/demo-guide/references/GUIDE.md": line,
        "rules/a.md": line,
    }
    mcp = served((copy(tmp_path, files=files), None))
    assert (await read(mcp, "agent://t/helper.md")).endswith(line)
    assert await read(mcp, GUIDE) == line
    assert await read(mcp, "rule://t/a.md") == line


async def test_includes_are_inlined_before_any_rewriter(tmp_path):
    files = guide(f"{ROOT}/shared/brief.md\n")
    files["shared/brief.md"] = (
        "See ${CLAUDE_PLUGIN_ROOT}/skills/demo-guide/references/GUIDE.md.\n"
    )
    seen = []
    mcp = served((copy(tmp_path, files=files), None))
    mcp.add_rewriter(lambda site, text: seen.append(text) or text)
    mcp.add_rewriter(to_mcp_form)
    assert await read(mcp) == HEAD + f"See {GUIDE}.\n"
    assert HEAD + files["shared/brief.md"] in seen
