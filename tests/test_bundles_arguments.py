"""A command's arguments in an archive, in Claude Code's form (BND-11, BND-12)."""

from __future__ import annotations

import json

import pytest
import yaml
from bundle_server import fetch, kit_server, members
from fastmcp.prompts import Prompt
from plugin_server import skill, write

from kubed.mcp import QuickMCP


async def shipped(tmp_path, command: str, **files: str) -> str:
    """``commands/go.md`` of the archive of a plugin whose ``go`` is ``command``."""
    mcp = kit_server(tmp_path, {"commands/go.md": command, **files})
    r = await fetch(mcp, "/plugins/kit/kit.zip")
    return members(r)["commands/go.md"].decode()


def command(body: str, *names: str) -> str:
    items = "".join(f"- name: {name}\n" for name in names)
    return f"---\narguments:\n{items}---\n{body}\n"


def body_of(member: str) -> str:
    return member.split("---\n", 2)[2].removesuffix("\n")


async def test_one_argument_is_all_the_arguments(tmp_path):
    text = (
        "---\ndescription: Go.\narguments:\n- name: target\n  required: true\n---\n"
        "Go {{ target }}.\n"
    )

    assert await shipped(tmp_path, text) == (
        '---\ndescription: Go.\narguments: ["target"]\n'
        'argument-hint: "[target]"\n---\nGo $ARGUMENTS.\n'
    )


async def test_each_of_several_goes_by_name(tmp_path):
    text = (
        "---\ndescription: Go.\narguments:\n- name: from\n  required: true\n"
        "- name: to\n  default: main\n---\n{{ from }} {{to}}\n"
    )

    assert await shipped(tmp_path, text) == (
        '---\ndescription: Go.\narguments: ["from", "to"]\n'
        'argument-hint: "[from] [to]"\n---\n$from $to\n'
    )


@pytest.mark.parametrize(
    ("names", "body", "written"),
    [
        (("a", "b"), "{{ b }}s", "$ARGUMENTS[1]s"),
        (("a", "b"), "{{ a }}[0]", "$ARGUMENTS[0][0]"),
        (("a",), "{{ a }}s", "$ARGUMENTSs"),
        (("a",), "{{ a }}[0]", "$ARGUMENTS[0][0]"),
        (("ARGUMENTS_FILE", "b"), "{{ ARGUMENTS_FILE }}", "$ARGUMENTS[0]"),
    ],
    ids=["word", "bracket", "lone-word", "lone-bracket", "arguments-prefix"],
)
async def test_a_placeholder_that_runs_on_goes_by_index(tmp_path, names, body, written):
    assert body_of(await shipped(tmp_path, command(body, *names))) == written


async def test_a_dollar_name_of_the_body_stays_text(tmp_path):
    body = r"echo $path $paths \$path $1 $ARGUMENTS ${path} {{ path }}"

    assert body_of(await shipped(tmp_path, command(body, "path"))) == (
        r"echo \$path $paths \$path $1 $ARGUMENTS ${path} $ARGUMENTS"
    )


async def test_the_authors_hint_and_keys_stay(tmp_path):
    text = (
        "---\nargument-hint: <where>\narguments:\n- name: a\n# about a\n"
        "disable-model-invocation: true\n---\n{{ a }}\n"
    )

    assert await shipped(tmp_path, text) == (
        '---\nargument-hint: <where>\narguments: ["a"]\n# about a\n'
        "disable-model-invocation: true\n---\n$ARGUMENTS\n"
    )


async def test_the_lines_around_the_arguments_stay(tmp_path):
    text = "---\n  arguments:\n  - name: a\n\n  model: inherit\n---\n\n{{ a }}\n"

    assert await shipped(tmp_path, text) == (
        '---\n  arguments: ["a"]\n  argument-hint: "[a]"\n\n  model: inherit\n---\n\n'
        "$ARGUMENTS\n"
    )


@pytest.mark.parametrize(
    ("entry", "follows"),
    [
        ("", "\n# invocation settings\n"),
        ("", "  # indented, after the last item\n\n"),
        ("  description:\n", "# after an empty value\n"),
        ("  description: |\n    # text of the value\n", "# after a block value\n"),
    ],
    ids=["blank-and-comment", "indented-comment", "empty-value", "block-value"],
)
async def test_what_follows_the_list_stays(tmp_path, entry, follows):
    # A comment is part of no YAML node, so the list ends at its last value.
    text = f"---\narguments:\n- name: a\n{entry}{follows}model: inherit\n---\n{{{{ a }}}}\n"

    assert await shipped(tmp_path, text) == (
        f'---\narguments: ["a"]\nargument-hint: "[a]"\n{follows}model: inherit\n---\n'
        "$ARGUMENTS\n"
    )


async def test_a_comment_between_items_goes_with_the_list(tmp_path):
    text = "---\narguments:\n- name: a\n  # about b\n- name: b\n---\n{{ a }}\n"

    assert await shipped(tmp_path, text) == (
        '---\narguments: ["a", "b"]\nargument-hint: "[a] [b]"\n---\n$a\n'
    )


async def test_a_header_in_flow_style_still_reads(tmp_path):
    text = "---\n{description: Go, arguments: [{name: a}]}\n---\n{{ a }}\n"

    header = (await shipped(tmp_path, text)).split("---\n")[1]

    assert yaml.safe_load(header) == {
        "description": "Go",
        "arguments": ["a"],
        "argument-hint": "[a]",
    }


async def test_a_command_with_no_argument_is_as_written(tmp_path):
    text = "---\ndescription: Go.\n---\nUse $ARGUMENTS and ${x}.\n"

    assert await shipped(tmp_path, text) == text


@pytest.mark.parametrize(
    "header",
    [
        "x-list: &l\n- name: a\narguments: *l",
        "<<: {arguments: [{name: a}]}",
        "? arguments\n: - name: a",
        "arguments: &x\n- name: a\ny: *x",
        "arguments:\n- &x\n  name: a\ny: *x",
    ],
    ids=["alias", "merge-key", "complex-key", "anchor", "item-anchor"],
)
async def test_arguments_that_cannot_be_replaced_keep_the_file(tmp_path, header):
    text = f"---\n{header}\n---\n{{{{ a }}}}\n"

    assert await shipped(tmp_path, text) == text


async def test_a_header_that_holds_itself_keeps_the_file(tmp_path):
    # Read twice, it cannot be compared with itself to check the edit.
    text = "---\nx: &x [*x]\narguments:\n- name: a\n---\n{{ a }}\n"

    assert await shipped(tmp_path, text) == text


async def test_a_command_only_the_servers_reader_reads_is_as_written(tmp_path):
    text = "---\ndescription: Go.\narguments: target\n---\nGo $target.\n"
    root = write(
        tmp_path / "kit",
        {
            ".claude-plugin/plugin.json": json.dumps({"name": "kit"}),
            "commands/go.md": text,
        },
    )
    mcp = QuickMCP("t", config={})
    mcp.command_reader(
        lambda text, path, name, plugin: Prompt.from_function(lambda: "Go.", name=name)
    )
    mcp.add_plugin(root, namespace="kit")
    mcp.serve_bundles()

    r = await fetch(mcp, "/plugins/kit/kit.zip")

    assert members(r)["commands/go.md"].decode() == text


async def test_a_link_in_a_command_is_still_translated(tmp_path):
    text = command("{{ a }} skill://kit/a/SKILL.md", "a")

    member = await shipped(tmp_path, text, **{"skills/a/SKILL.md": skill("a")})

    assert body_of(member) == "$ARGUMENTS ${CLAUDE_PLUGIN_ROOT}/skills/a/SKILL.md"
