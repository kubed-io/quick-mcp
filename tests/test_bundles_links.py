"""An archive names its own files by path, where MCP named them by address (BND-9,
BND-10)."""

from __future__ import annotations

from bundle_server import fetch, kit_server, members
from library_server import Notes
from plugin_server import agent_md, skill, write

from kubed.mcp.resources import Library, collection, item

PREFIX = {"X-MCP-Resource-Prefix": "kb+"}
# Every link here is to a file of the archive.
LINKED = {
    "skills/a/SKILL.md": skill("a")
    + "Own: skill://kit/a/references/x.md\nSibling: skill://kit/b/SKILL.md\n",
    "skills/a/references/x.md": "Back to skill://kit/b/SKILL.md\n",
    "skills/b/SKILL.md": skill("b"),
    "commands/go.md": "---\ndescription: Go.\n---\nRead skill://kit/a/SKILL.md\n",
    "agents/check.md": agent_md("check") + "Read skill://kit/a/SKILL.md\n",
}


async def archive(tmp_path, files=LINKED, headers=None) -> dict[str, str]:
    r = await fetch(kit_server(tmp_path, files), "/plugins/kit/kit.zip", headers)
    return {path: data.decode() for path, data in members(r).items()}


async def test_a_skill_links_its_own_files_and_its_siblings(tmp_path):
    shipped = await archive(tmp_path)

    assert shipped["skills/a/SKILL.md"].endswith(
        "Own: references/x.md\nSibling: ../b/SKILL.md\n"
    )
    assert shipped["skills/a/references/x.md"] == "Back to ../b/SKILL.md\n"


async def test_a_command_or_agent_links_from_the_root(tmp_path):
    shipped = await archive(tmp_path)

    for path in ("commands/go.md", "agents/check.md"):
        assert shipped[path].endswith("Read ${CLAUDE_PLUGIN_ROOT}/skills/a/SKILL.md\n")


async def test_the_gateway_form_is_translated(tmp_path):
    plain = await archive(tmp_path / "plain")
    prefixed = await archive(tmp_path / "prefixed", headers=PREFIX)

    assert prefixed == plain


async def test_the_same_prefix_gives_the_same_bytes(tmp_path):
    mcp = kit_server(tmp_path, LINKED)

    first = await fetch(mcp, "/plugins/kit/kit.zip", PREFIX)
    second = await fetch(mcp, "/plugins/kit/kit.zip", PREFIX)

    assert first.content == second.content


async def test_what_is_not_in_the_archive_stays(tmp_path):
    kept = (
        "prompt://kit/go.md agent://kit/check.md skill://other/z/SKILL.md "
        "skill://kit/a ${CLAUDE_PLUGIN_ROOT}/skills/a/SKILL.md\n"
    )
    mcp = kit_server(tmp_path, {**LINKED, "skills/b/SKILL.md": skill("b") + kept})
    other = write(tmp_path / "other", {"skills/z/SKILL.md": skill("z")})
    mcp.add_plugin(other, namespace="other")

    shipped = members(await fetch(mcp, "/plugins/kit/kit.zip"))

    assert shipped["skills/b/SKILL.md"].decode().endswith(kept)


async def test_a_link_is_matched_whole(tmp_path):
    body = (
        "skill://kit/a/SKILL.mdx\nskill://kit/a/references/x.md#part\n"
        "Then skill://kit/b/SKILL.md.\n"
    )
    shipped = await archive(
        tmp_path, {**LINKED, "skills/a/SKILL.md": skill("a") + body}
    )

    assert shipped["skills/a/SKILL.md"].endswith(
        "skill://kit/a/SKILL.mdx\nreferences/x.md#part\nThen ../b/SKILL.md.\n"
    )


async def test_a_binary_file_goes_in_as_served(tmp_path):
    png = b"\x89PNG\r\n\x1a\nskill://kit/a/SKILL.md"
    (tmp_path / "kit/skills/a/assets").mkdir(parents=True)
    (tmp_path / "kit/skills/a/assets/logo.png").write_bytes(png)
    mcp = kit_server(tmp_path, LINKED)

    shipped = members(await fetch(mcp, "/plugins/kit/kit.zip"))

    assert shipped["skills/a/assets/logo.png"] == png


NOTE = "notes://notes/x"
X = ("lib/x.md", NOTE)


def extra_server(tmp_path, files, *pairs):
    """``kit_server`` of ``files`` with ``Notes``, adding ``pairs`` to the archive."""
    mcp = kit_server(tmp_path, files, extra_files=lambda plugin, view: list(pairs))
    mcp.add_library(Notes())
    return mcp


async def shipped_by(mcp, headers=None) -> dict[str, bytes]:
    return members(await fetch(mcp, "/plugins/kit/kit.zip", headers))


async def test_a_skill_links_an_extra_file(tmp_path):
    files = {
        "skills/a/SKILL.md": skill("a") + f"See {NOTE}\n",
        "skills/a/references/x.md": f"See {NOTE}\n",
    }

    shipped = await shipped_by(extra_server(tmp_path, files, X))

    for path in files:
        assert shipped[path].decode().endswith("See ../../lib/x.md\n")


async def test_a_command_or_agent_links_an_extra_file_from_the_root(tmp_path):
    files = {
        "commands/go.md": f"---\ndescription: Go.\n---\nRead {NOTE}\n",
        "agents/check.md": agent_md("check") + f"Read {NOTE}\n",
    }

    shipped = await shipped_by(extra_server(tmp_path, files, X))

    for path in files:
        assert shipped[path].endswith(b"Read ${CLAUDE_PLUGIN_ROOT}/lib/x.md\n")


SAID = f"Read skill://kit/a/SKILL.md#part and {NOTE}.\n"


# Each place an extra file is put, and what its two links are from there.
EXPECTED = {
    "guide.md": "Read skills/a/SKILL.md#part and lib/x.md.\n",
    "docs/deep/guide.md": "Read ../../skills/a/SKILL.md#part and ../../lib/x.md.\n",
    "skills/a/guide.md": "Read SKILL.md#part and ../../lib/x.md.\n",
    # Claude Code loads these as a command and an agent, and fills the variable.
    **dict.fromkeys(
        ("commands/extra.md", "agents/extra.md"),
        "Read ${CLAUDE_PLUGIN_ROOT}/skills/a/SKILL.md#part"
        " and ${CLAUDE_PLUGIN_ROOT}/lib/x.md.\n",
    ),
}


class Guides(Library):
    """A text and a binary file of the same words; a library's text takes the
    gateway's prefix."""

    scheme = "guides"

    @collection("guides")
    def guides(self, caller):
        return []

    @item("guides/{guide_id}")
    def guide(self, caller, guide_id):
        return SAID if guide_id == "text" else SAID.encode()


def guided(tmp_path):
    """A server whose extra files are ``Guides``' text at three depths, its binary
    file, and the note they name."""
    mcp = extra_server(
        tmp_path,
        {"skills/a/SKILL.md": skill("a") + f"See {NOTE}\n"},
        *((path, "guides://guides/text") for path in EXPECTED),
        ("lib/guide.bin", "guides://guides/binary"),
        X,
    )
    mcp.add_library(Guides())
    return mcp


async def test_an_extra_files_own_links_are_written_for_its_place(tmp_path):
    mcp = guided(tmp_path)
    first = await fetch(mcp, "/plugins/kit/kit.zip")
    second = await fetch(mcp, "/plugins/kit/kit.zip")

    shipped = members(first)

    for path, text in EXPECTED.items():
        assert shipped[path].decode() == text
    assert shipped["lib/guide.bin"] == SAID.encode()
    assert second.content == first.content


async def test_an_extra_files_gateway_form_is_translated(tmp_path):
    plain = await shipped_by(guided(tmp_path / "plain"))
    prefixed = await shipped_by(guided(tmp_path / "prefixed"), PREFIX)

    assert prefixed == plain


async def test_an_extra_file_left_out_is_not_linked(tmp_path):
    gone = "notes://notes/none notes://notes/odd"
    files = {"skills/a/SKILL.md": skill("a") + f"{NOTE} {gone} notes://notes/kept\n"}
    mcp = extra_server(
        tmp_path,
        files,
        ("skills/a/SKILL.md", NOTE),
        ("lib/none.md", "notes://notes/none"),
        ("../odd.md", "notes://notes/odd"),
        ("lib/kept.md", "notes://notes/kept"),
    )

    shipped = await shipped_by(mcp)

    assert (
        shipped["skills/a/SKILL.md"]
        .decode()
        .endswith(f"{NOTE} {gone} ../../lib/kept.md\n")
    )


async def test_an_address_with_two_paths_links_the_first(tmp_path):
    files = {
        "skills/a/SKILL.md": skill("a") + f"See {NOTE}\n",
        "commands/go.md": "---\ndescription: Go.\n---\nRead skill://kit/a/SKILL.md\n",
    }
    mcp = extra_server(
        tmp_path,
        files,
        X,
        ("lib/y.md", NOTE),
        ("lib/a.md", "skill://kit/a/SKILL.md"),
    )

    shipped = await shipped_by(mcp)

    assert shipped["skills/a/SKILL.md"].endswith(b"See ../../lib/x.md\n")
    assert shipped["commands/go.md"].endswith(
        b"Read ${CLAUDE_PLUGIN_ROOT}/skills/a/SKILL.md\n"
    )
