"""Reading one rule file: its trigger, globs and description (RUL-3 to RUL-7)."""

from __future__ import annotations

import pytest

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
        ("alwaysApply: true\nglobs: [a]", "always_on", ()),
        ("paths:\n- src/**/*.ts\n- lib/**", "glob", ("src/**/*.ts", "lib/**")),
        ("applyTo: '**/*.ts, **/*.tsx'", "glob", ("**/*.ts", "**/*.tsx")),
        ("alwaysApply: false\ndescription: When testing.", "model_decision", ()),
        ("alwaysApply: false", "manual", ()),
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
        ("trigger: sometimes", "trigger 'sometimes' is not always_on, glob, model_decision or manual"),
        ("trigger: 3", "trigger '3' is not always_on, glob, model_decision or manual"),
        ("trigger: glob", "trigger glob needs globs"),
        ("trigger: model_decision", "trigger model_decision needs a description"),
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
        ("---\nwhen: 2026-12-02\n---\n", "its frontmatter is not representable as JSON"),
    ],
)
def test_a_header_that_does_not_read_skips(text, reason):
    assert parse_rule(text, "r") == reason


def test_a_model_decision_rule_takes_its_heading():
    rule = parse_rule("---\ntrigger: model_decision\n---\n# Testing\n\nBody.\n", "r")
    assert (rule.trigger, rule.description) == ("model_decision", "Testing")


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
    rule = parse_rule("---\ndescription:\nglobs:\nalwaysApply: true\n---\nUse tabs.\n", "r")
    assert (rule.trigger, rule.globs, rule.description) == ("always_on", (), None)


def test_a_yaml_comment_is_not_the_description():
    rule = parse_rule("---\n# owner: docs\ntrigger: model_decision\n---\n# Docs style\n", "r")
    assert (rule.trigger, rule.description) == ("model_decision", "Docs style")


def test_rule_meta_has_a_description_only_when_the_rule_does():
    with_text = parse_rule("---\ntrigger: glob\nglobs: a\n---\n# T\n", "r")
    assert rule_meta(with_text) == {
        META_KEY: {"name": "r", "trigger": "glob", "globs": ["a"], "description": "T"}
    }
    without = parse_rule("---\nalwaysApply: true\n---\nBody.\n", "r")
    assert rule_meta(without) == {META_KEY: {"name": "r", "trigger": "always_on", "globs": []}}
