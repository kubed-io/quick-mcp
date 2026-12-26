"""Reading one rule file: its trigger, globs and description (RUL-3 to RUL-7)."""

from __future__ import annotations

import logging
import os

import pytest
from fastmcp import Client
from gateway_server import over_http
from plugin_server import command_md, served, skill, write
from skill_server import read_directory, read_json

from kubed.mcp import QuickMCP
from kubed.mcp.plugins import PluginError, View, read_plugin, to_mcp_form
from kubed.mcp.rules import META_KEY, Rule, parse_rule, rule_meta

pytestmark = pytest.mark.unit


def test_a_file_with_no_header_is_always_on():
    assert parse_rule("# Style\n\nTwo spaces.\n", "AGENTS") == Rule(
        "AGENTS", "always_on", (), "Style", {}
    )


@pytest.mark.parametrize(
    ("header", "trigger", "globs"),
    [
        ("trigger: Glob\nglobs: '**/*.py'", "glob", ("**/*.py",)),
        ("trigger: always_on\npaths: [a]", "always_on", ()),
        ("alwaysApply: true\nglobs: [a]", "always_on", ()),
        ("paths:\n- src/**/*.ts\n- lib/**", "glob", ("src/**/*.ts", "lib/**")),
        ("applyTo: '**/*.ts, **/*.tsx'", "glob", ("**/*.ts", "**/*.tsx")),
        ("alwaysApply: false\nglobs: '*.py'", "glob", ("*.py",)),
        ("description: Always.", "always_on", ()),
    ],
)
def test_the_trigger_is_the_first_that_applies(header, trigger, globs):
    rule = parse_rule(f"---\n{header}\n---\nBody.\n", "r")
    assert isinstance(rule, Rule)
    assert (rule.trigger, rule.globs) == (trigger, globs)


@pytest.mark.parametrize(
    ("header", "reason"),
    [
        ("trigger: sometimes", "trigger 'sometimes' is not always_on or glob"),
        ("trigger: 3", "trigger '3' is not always_on or glob"),
        ("trigger: glob", "trigger glob needs globs"),
        (
            "trigger: model_decision\ndescription: When testing.",
            "trigger 'model_decision' is a skill: write it as one",
        ),
        (
            "trigger: model_decision\nglobs: a",
            "trigger 'model_decision' is a skill: write it as one",
        ),
        ("trigger: manual", "trigger 'manual' is a command: write it as one"),
        ("trigger: Manual", "trigger 'manual' is a command: write it as one"),
        (
            "alwaysApply: false\ndescription: When testing.",
            "alwaysApply false with no globs is a skill: write it as one",
        ),
        (
            "description: When testing.\nglobs:\nalwaysApply: false",
            "alwaysApply false with no globs is a skill: write it as one",
        ),
        (
            "alwaysApply: false",
            "alwaysApply false with no globs is a command: write it as one",
        ),
        ("paths: 3", "paths is not a string or a list of strings"),
        ("globs: [a, 1]", "globs is not a string or a list of strings"),
        ("description: [a]", "description is not a string"),
    ],
)
def test_what_breaks_a_rule_skips_it(header, reason):
    assert parse_rule(f"---\n{header}\n---\nBody.\n", "r") == reason


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("---\ntrigger: glob\n", "its frontmatter is not terminated"),
        ("---\n[a\n---\n", "its frontmatter is not valid YAML"),
        ("---\n- a\n---\n", "its frontmatter is not a mapping"),
        (
            "---\nwhen: 2026-12-02\n---\n",
            "its frontmatter is not representable as JSON",
        ),
    ],
)
def test_a_header_that_does_not_read_skips(text, reason):
    assert parse_rule(text, "r") == reason


def test_alwaysapply_false_with_a_heading_is_a_skill():
    text = "---\nalwaysApply: false\n---\n# Testing\n\nBody.\n"
    assert (
        parse_rule(text, "r")
        == "alwaysApply false with no globs is a skill: write it as one"
    )


def test_globs_come_from_the_first_key_present():
    rule = parse_rule("---\nglobs: ''\npaths: [a]\n---\nBody.\n", "r")
    assert (rule.trigger, rule.globs) == ("always_on", ())


def test_patterns_are_trimmed_deduplicated_and_ordered():
    rule = parse_rule("---\nglobs: ' b , a,, b '\n---\nBody.\n", "r")
    assert rule.globs == ("b", "a")


def test_a_rule_that_is_not_glob_keeps_its_globs_in_its_frontmatter():
    rule = parse_rule("---\nalwaysApply: true\nglobs: a\n---\nBody.\n", "r")
    assert rule.globs == ()
    assert rule.frontmatter["globs"] == "a"


def test_the_description_collapses_whitespace():
    rule = parse_rule("---\ndescription: '  Use\n  two   spaces '\n---\nBody.\n", "r")
    assert rule.description == "Use two spaces"


def test_a_blank_description_falls_to_the_heading():
    text = "---\ndescription: '  '\n---\n```\n# x\n```\n# Real\n"
    assert parse_rule(text, "r").description == "Real"


def test_an_empty_header_is_a_rule_with_no_keys():
    rule = parse_rule("---\n---\nBody.\n", "r")
    assert (rule.trigger, rule.frontmatter) == ("always_on", {})


def test_a_null_key_is_absent():
    rule = parse_rule(
        "---\ndescription:\nglobs:\nalwaysApply: true\n---\nUse tabs.\n", "r"
    )
    assert (rule.trigger, rule.globs, rule.description) == ("always_on", (), None)


def test_a_yaml_comment_is_not_the_description():
    rule = parse_rule("---\n# owner: docs\npaths: a\n---\n# Docs style\n", "r")
    assert (rule.trigger, rule.description) == ("glob", "Docs style")


def test_rule_meta_has_a_description_only_when_the_rule_does():
    with_text = parse_rule("---\ntrigger: glob\nglobs: a\n---\n# T\n", "r")
    assert rule_meta(with_text) == {
        META_KEY: {"name": "r", "trigger": "glob", "globs": ["a"], "description": "T"}
    }
    without = parse_rule("---\nalwaysApply: true\n---\nBody.\n", "r")
    assert rule_meta(without) == {
        META_KEY: {"name": "r", "trigger": "always_on", "globs": []}
    }


# ---- finding rules and claiming them (RUL-2, RUL-3, RUL-9) --------------------------


def rules_plugin(tmp_path, files, name="p", namespace=None):
    root = write(tmp_path / name, {f"rules/{k}": v for k, v in files.items()})
    return served((root, namespace)).plugins[0]


def test_rules_are_the_md_files_at_any_depth_in_rules(tmp_path):  # Review Focus 3
    root = write(
        tmp_path / "p",
        {
            "rules/b.md": "B.\n",
            "rules/AGENTS.md": "A.\n",
            "rules/sub/c.md": "C.\n",
            "rules/.hidden.md": "H.\n",
            "rules/.dot/d.md": "D.\n",
            "rules/notes.txt": "N.\n",
        },
    )
    write(tmp_path / "away", {"outside.md": "O.\n"})
    (root / "rules" / "out.md").symlink_to(tmp_path / "away" / "outside.md")
    plugin = served((root, None)).plugins[0]
    assert plugin.rules == (
        "rule://t/AGENTS.md",
        "rule://t/b.md",
        "rule://t/sub/c.md",
    )
    assert plugin.skipped == ()


def test_a_rules_folder_outside_the_root_is_none(tmp_path):
    root = write(tmp_path / "p", {"commands/x.md": command_md()})
    write(tmp_path / "away", {"a.md": "A.\n"})
    (root / "rules").symlink_to(tmp_path / "away")
    plugin = served((root, None)).plugins[0]
    assert plugin.components.rules == () and plugin.rules == ()


def test_read_plugin_names_the_folder_and_reads_no_rule(tmp_path):
    root = write(tmp_path / "p", {"rules/a.md": "A.\n"})
    assert read_plugin(root).components.rules == ("rules",)
    assert read_plugin(root).rules == ()


def test_a_manifest_rules_field_is_ignored(tmp_path):
    root = write(
        tmp_path / "p",
        {
            ".claude-plugin/plugin.json": '{"name": "p", "rules": "./elsewhere"}',
            "rules/a.md": "A.\n",
            "elsewhere/z.md": "Z.\n",
        },
    )
    assert served((root, None)).plugins[0].rules == ("rule://t/a.md",)
    mcp = QuickMCP("t")
    plugin = mcp.add_plugin(
        write(
            tmp_path / "q",
            {".claude-plugin/plugin.json": '{"name": "q"}', "rules/a.md": "A.\n"},
        ),
        manifest={"strict": False, "rules": "x"},
    )
    assert plugin.rules == ("rule://t/a.md",)


def test_a_rule_at_its_folders_index_is_skipped(tmp_path):  # Review Focus 3
    plugin = rules_plugin(tmp_path, {"_index.md": "I.\n", "ok.md": "Ok.\n"})
    reason = "its address rule://t/_index.md is its folder's index"
    assert ("rules/_index.md", reason) in plugin.skipped
    assert plugin.rules == ("rule://t/ok.md",)


def test_a_file_that_is_not_utf8_is_skipped(tmp_path, caplog):
    root = write(tmp_path / "p", {"rules/ok.md": "Ok.\n"})
    (root / "rules" / "bad.md").write_bytes(b"\xff\xfe not utf8")
    with caplog.at_level(logging.WARNING):
        plugin = served((root, None)).plugins[0]
    assert "rules/bad.md is skipped:" in caplog.text
    assert plugin.skipped[0][0] == "rules/bad.md"


def test_an_unusable_stem_skips_the_rule(tmp_path):
    plugin = rules_plugin(tmp_path, {"a b.md": "A.\n"})
    assert ("rules/a b.md", "rule name 'a b' is not a usable name") in plugin.skipped


def test_a_folder_names_the_rule(tmp_path):
    plugin = rules_plugin(tmp_path, {"go/style.md": "S.\n", "go_style.md": "T.\n"})
    assert plugin.rules == ("rule://t/go/style.md",)
    assert plugin.skipped[0][0] == "rules/go_style.md"
    assert (
        "rule go_style is already served by rules/go/style.md" in plugin.skipped[0][1]
    )


def test_a_broken_rule_is_skipped_and_the_rest_serve(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        plugin = rules_plugin(
            tmp_path,
            {"x.md": "---\ntrigger: glob\n---\nB.\n", "ok.md": "Ok.\n"},
        )
    assert ("rules/x.md", "trigger glob needs globs") in plugin.skipped
    assert "rules/x.md is skipped: trigger glob needs globs" in caplog.text
    assert "rule " in caplog.text
    assert plugin.rules == ("rule://t/ok.md",)


def test_a_leading_bom_makes_the_header_body(tmp_path):
    # As split_frontmatter reads commands and agents: the BOM stays, so no header.
    header = "---\ntrigger: glob\n---\nBody.\n"
    plugin = rules_plugin(tmp_path, {"plain.md": header, "bom.md": "\ufeff" + header})
    assert plugin.rules == ("rule://t/bom.md",)
    parsed = parse_rule("\ufeff" + header, "bom")
    assert (parsed.trigger, parsed.globs, dict(parsed.frontmatter)) == (
        "always_on",
        (),
        {},
    )
    assert [path for path, _ in plugin.skipped] == ["rules/plain.md"]


def grafana(tmp_path):
    loki = write(tmp_path / "loki", {"rules/yaml.md": "L.\n"})
    k6 = write(tmp_path / "k6", {"rules/yaml.md": "K.\n"})
    return loki, k6


def test_a_name_another_plugin_holds_skips_the_rule(tmp_path, caplog):
    loki, k6 = grafana(tmp_path)
    mcp = served((loki, "grafana/loki"))
    with caplog.at_level(logging.WARNING):
        mcp.add_plugin(k6, namespace="grafana/k6")
    loki_p, k6_p = mcp.plugins
    assert loki_p.rules == ("rule://grafana/loki/yaml.md",)
    assert k6_p.rules == ()
    reason = "rule grafana_yaml is already served by plugin loki"
    assert ("rules/yaml.md", reason) in k6_p.skipped
    assert mcp.plugins[-1] is k6_p  # never refused
    assert caplog.text.count(reason) == 1


def alpha_beta(tmp_path):
    return (
        write(tmp_path / "alpha", {"rules/a.md": "A.\n"}),
        write(tmp_path / "beta", {"rules/a.md": "B.\n"}),
    )


def test_an_address_another_plugin_holds_skips_the_rule(tmp_path):
    alpha, beta = alpha_beta(tmp_path)
    mcp = served((alpha, None), (beta, None))
    reason = "rule a is already served by plugin alpha"
    assert ("rules/a.md", reason) in mcp.plugins[1].skipped


def test_a_kept_plugin_serves_its_rule_once_the_owner_leaves(tmp_path, caplog):
    alpha, beta = alpha_beta(tmp_path)
    mcp = served((alpha, None), (beta, None))
    staging = mcp.plugin_set()
    assert staging.keep(mcp.plugins[1]).rules == ("rule://t/a.md",)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        both = mcp.plugin_set()
        both.keep(mcp.plugins[0])
        both.keep(mcp.plugins[1])
        mcp.serve(both)
    assert "is skipped" not in caplog.text  # the skip was warned at the first entry


def test_rules_never_refuse_a_plugin_and_prompts_still_do(tmp_path):
    alpha = write(
        tmp_path / "alpha", {"rules/a.md": "A.\n", "commands/c.md": command_md()}
    )
    beta = write(tmp_path / "beta", {"rules/a.md": "B.\n"})
    gamma = write(
        tmp_path / "gamma", {"rules/a.md": "G.\n", "commands/c.md": command_md()}
    )
    mcp = served((alpha, None))
    assert mcp.add_plugin(beta).rules == ()
    with pytest.raises(PluginError, match="prompt c is already served by plugin alpha"):
        mcp.add_plugin(gamma)


def test_plugin_rules_are_in_name_order_not_path_order(tmp_path):
    # Path order is a/z.md, a-b.md, a.md; the names are a_z, a-b and a.
    plugin = rules_plugin(
        tmp_path, {"a.md": "A.\n", "a-b.md": "B.\n", "a/z.md": "Z.\n"}
    )
    assert plugin.rules == ("rule://t/a.md", "rule://t/a-b.md", "rule://t/a/z.md")


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="a folder cannot be made unreadable to this user",
)
def test_a_rules_folder_that_cannot_be_listed_is_a_note(tmp_path):
    root = write(
        tmp_path / "p", {"rules/d/x.md": "X.\n", "commands/c.md": command_md()}
    )
    (root / "rules" / "d").chmod(0)
    try:
        plugin = served((root, None)).plugins[0]
    finally:
        (root / "rules" / "d").chmod(0o700)
    note = next(n for n in plugin.components.notes if "cannot be listed" in n)
    assert note.startswith("rules entry 'rules") and "Permission denied" in note
    assert plugin.rules == () and plugin.prompts == ("c",)


# Serving (RUL-8, RUL-10, RUL-11, RUL-13)

YAML = "---\nglobs: '**/*.yaml'\ndescription: YAML style.\n---\nTwo spaces.\n"


async def text_of(client, uri: str) -> str:
    (content,) = await client.read_resource(uri)
    return content.text


async def test_a_rule_reads_as_its_file(tmp_path):
    mcp = served((write(tmp_path / "p", {"rules/yaml-style.md": YAML}), None))
    async with Client(mcp.server) as client:
        (content,) = await client.read_resource("rule://t/yaml-style.md")
    assert (content.mime_type, content.text) == ("text/markdown", YAML)


CRLF_RULE = b"---\r\nglobs: '*.py'\r\n---\r\nTwo.\r\n"


@pytest.mark.parametrize("changing", [False, True])
async def test_a_crlf_rule_reads_as_its_bytes(tmp_path, changing):
    root = tmp_path / "p"
    (root / "rules").mkdir(parents=True)
    (root / "rules" / "c.md").write_bytes(CRLF_RULE)
    mcp = served((root, None))
    mcp.add_rewriter(
        lambda site, text: text.replace("Two", "Six") if changing else text
    )
    async with Client(mcp.server) as client:
        text = await text_of(client, "rule://t/c.md")
    expected = CRLF_RULE.decode("utf-8")
    assert text == (
        expected.replace("\r\n", "\n").replace("Two", "Six") if changing else expected
    )


async def test_a_rule_named_index_leaves_the_folders_index(tmp_path):
    root = write(tmp_path / "p", {"rules/_index.md": YAML, "rules/a.md": YAML})
    mcp = served((root, None))
    async with Client(mcp.server) as client:
        text = await text_of(client, "rule://t/_index.md")
    assert "rule://t/a.md" in text and "Two spaces" not in text


async def test_rules_are_listed_only_on_request(tmp_path):  # DLV-18
    mcp = served((write(tmp_path / "p", {"rules/a.md": YAML}), None))
    async with Client(mcp.server) as client:
        listed_now = [str(r.uri) for r in await client.list_resources()]
    assert not [u for u in listed_now if u.startswith("rule://")]
    for header, shown in (("skills,prompts,agents,rules", 1), ("rules", 1), ("", 0)):
        async with over_http(mcp, headers={"X-MCP-Listed": header}) as client:
            rows = [str(r.uri) for r in await client.list_resources()]
        assert len([u for u in rows if u.startswith("rule://")]) == shown


async def test_a_rules_row_carries_its_meta(tmp_path):
    mcp = served((write(tmp_path / "p", {"rules/yaml-style.md": YAML}), None))
    async with Client(mcp.server) as client:
        rows = await read_json(client, "rule://t/_index.json")
    assert rows == [
        {
            "uri": "rule://t/yaml-style.md",
            "name": "yaml-style",
            "description": "YAML style.",
            "mimeType": "text/markdown",
            "_meta": {
                "io.kubed/rule": {
                    "name": "yaml-style",
                    "trigger": "glob",
                    "globs": ["**/*.yaml"],
                    "description": "YAML style.",
                }
            },
        }
    ]


async def test_the_namespace_is_the_rules_folder(tmp_path):
    top = write(tmp_path / "top", {"rules/a.md": "A.\n"})
    loki = write(tmp_path / "loki", {"rules/b.md": "B.\n"})
    mcp = served((top, "grafana"), (loki, "grafana/loki"))
    async with Client(mcp.server) as client:
        rows = (await read_directory(client, uri="rule://grafana"))["resources"]
    folder = {
        "uri": "rule://grafana/loki",
        "name": "grafana/loki",
        "mimeType": "inode/directory",
        "description": "A folder of rules in grafana/loki",
    }
    assert folder in [{k: r.get(k) for k in folder} for r in rows]
    # A leading part of a namespace is a folder too (RUL-19).
    only = served((loki, "grafana/loki"))
    async with Client(only.server) as client:
        rows = (await read_directory(client, uri="rule://grafana"))["resources"]
        assert (await read_directory(client, uri="rule://grafana/loki"))["resources"]
    assert rows == [folder]


async def test_a_folder_of_rules_answers_without_a_skill(tmp_path):
    mcp = served((write(tmp_path / "p", {"rules/go/a.md": "A.\n"}), None))
    async with Client(mcp.server) as client:
        rows = (await read_directory(client, uri="rule://t/go"))["resources"]
    assert [r["uri"] for r in rows] == ["rule://t/go/a.md"]


async def test_a_plugin_the_view_leaves_out_has_no_rules(tmp_path):
    root = write(tmp_path / "p", {"rules/a.md": "A.\n"})
    mcp = served((root, None))
    plugin = mcp.plugins[0]
    mcp.plugin_view(lambda: View("none", lambda plugin: False))
    async with Client(mcp.server) as client:
        with pytest.raises(Exception, match="not found"):
            await client.read_resource("rule://t/a.md")
        with pytest.raises(Exception, match="not found"):
            await read_directory(client, uri="rule://t")
    assert plugin.rules == ("rule://t/a.md",)


async def test_a_rewriter_sees_each_rule(tmp_path):
    seen = []
    mcp = served((write(tmp_path / "p", {"rules/a.md": "A.\n"}), None))
    mcp.add_rewriter(lambda site, text: seen.append(site) or text)
    async with Client(mcp.server) as client:
        await client.read_resource("rule://t/a.md")
    assert ("rule", "rules/a.md", "rule://t/a.md") in {
        (s.kind, s.path, s.uri) for s in seen
    }


async def test_to_mcp_form_writes_a_rules_local_forms(tmp_path):
    root = write(
        tmp_path / "p",
        {
            "skills/guide/SKILL.md": skill("guide"),
            "rules/a.md": "See ${CLAUDE_PLUGIN_ROOT}/skills/guide/SKILL.md and p:guide.\n",
        },
    )
    mcp = served((root, None))
    mcp.add_rewriter(to_mcp_form)
    async with Client(mcp.server) as client:
        text = await text_of(client, "rule://t/a.md")
    assert text == "See skill://t/guide/SKILL.md and skill://t/guide/SKILL.md.\n"


def two_rules(tmp_path):
    return served(
        (
            write(
                tmp_path / "p",
                {
                    "rules/a.md": "---\ntrigger: glob\nglobs: '*'\n---\nA.\n",
                    "rules/b.md": "B.\n",
                },
            ),
            None,
        )
    )


async def test_a_rewrite_that_changes_the_trigger_fails_the_rule(tmp_path, caplog):
    mcp = two_rules(tmp_path)
    mcp.add_rewriter(
        lambda site, text: text.replace("trigger: glob", "trigger: always_on")
    )
    with caplog.at_level(logging.ERROR):
        async with Client(mcp.server) as client:
            with pytest.raises(Exception, match="not found"):
                await client.read_resource("rule://t/a.md")
            rows = await read_json(client, "rule://t/_index.json")
    assert [r["uri"] for r in rows] == ["rule://t/b.md"]
    assert "its trigger is now 'always_on', not 'glob'" in caplog.text


async def test_a_rewrite_that_breaks_the_rule_fails_it(tmp_path, caplog):
    mcp = two_rules(tmp_path)
    mcp.add_rewriter(lambda site, text: text.replace("globs: '*'\n", "globs: []\n"))
    with caplog.at_level(logging.ERROR):
        async with Client(mcp.server) as client:
            with pytest.raises(Exception, match="not found"):
                await client.read_resource("rule://t/a.md")
    assert "trigger glob needs globs" in caplog.text


async def test_a_rewritten_description_is_in_the_row(tmp_path):
    mcp = served((write(tmp_path / "p", {"rules/a.md": YAML}), None))
    mcp.add_rewriter(lambda site, text: text.replace("YAML style.", "Yaml."))
    async with Client(mcp.server) as client:
        (row,) = await read_json(client, "rule://t/_index.json")
    assert row["description"] == "Yaml."
    assert row["_meta"]["io.kubed/rule"]["description"] == "Yaml."


async def test_one_address_is_one_plugins_rule_across_nested_namespaces(tmp_path):
    x = write(tmp_path / "x", {"rules/b/c.md": "FROM X.\n"})
    y = write(tmp_path / "y", {"rules/c.md": "FROM Y.\n"})
    mcp = served((x, "a"), (y, "a/b"))
    x_p, y_p = mcp.plugins
    assert x_p.rules == ("rule://a/b/c.md",)
    assert y_p.rules == ()
    reason = "rule://a/b/c.md is already served by plugin x"
    assert ("rules/c.md", reason) in y_p.skipped
    async with Client(mcp.server) as client:
        assert await text_of(client, "rule://a/b/c.md") == "FROM X.\n"
        rows = await read_json(client, "rule://a/b/_index.json")
    assert [row["name"] for row in rows] == ["a_b_c"]


async def test_a_view_that_admits_one_plugin_serves_only_its_rules(tmp_path):
    a = write(tmp_path / "a", {"rules/a.md": "A.\n"})
    b = write(tmp_path / "b", {"rules/b.md": "B.\n"})
    mcp = served((a, "pa"), (b, "pb"))
    mcp.plugin_view(lambda: View("a-only", lambda plugin: plugin.name == "a"))
    async with Client(mcp.server) as client:
        assert await text_of(client, "rule://pa/a.md") == "A.\n"
        with pytest.raises(Exception, match="not found"):
            await client.read_resource("rule://pb/b.md")
        with pytest.raises(Exception, match="not found"):
            await read_directory(client, uri="rule://pb")
        rows = (await read_directory(client, uri="rule://pa"))["resources"]
    assert [r["uri"] for r in rows] == ["rule://pa/a.md"]


async def test_a_rule_folders_index_reads_under_a_rewriter(tmp_path):
    mcp = served((write(tmp_path / "p", {"rules/go/a.md": "A.\n"}), None))
    mcp.add_rewriter(lambda site, text: text)
    async with Client(mcp.server) as client:
        md = await text_of(client, "rule://t/go/_index.md")
        rows = await read_json(client, "rule://t/go/_index.json")
    assert "rule://t/go/a.md" in md
    assert [row["uri"] for row in rows] == ["rule://t/go/a.md"]
