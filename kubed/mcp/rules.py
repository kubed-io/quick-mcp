"""A plugin's rules: reading one rule file into its trigger, globs and description.

A rule is Markdown with an optional YAML header. Its trigger is the first of
``always_on``, ``glob``, ``model_decision`` and ``manual`` that applies (RUL-4).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import yaml

from .prompts import _survives_json, split_frontmatter
from .skills import _heading

__all__ = ["META_KEY", "TRIGGERS", "Rule", "parse_rule", "rule_meta"]

META_KEY = "io.kubed/rule"
TRIGGERS = ("always_on", "glob", "model_decision", "manual")
GLOB_KEYS = ("globs", "paths", "glob", "applyTo")


@dataclass(frozen=True)
class Rule:
    """One rule: its name, one trigger, the globs it listens to (``()`` unless the
    trigger is ``glob``), its description, and its header as parsed."""

    name: str
    trigger: str
    globs: tuple[str, ...]
    description: str | None
    frontmatter: Mapping[str, Any]


def _globs(header: Mapping[str, Any]) -> tuple[str, ...] | str:
    """The patterns of the first glob key present, or the reason they do not read."""
    for key in GLOB_KEYS:
        value = header.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            parts = value.split(",")
        elif isinstance(value, list) and all(isinstance(v, str) for v in value):
            parts = value
        else:
            return f"{key} is not a string or a list of strings"
        return tuple(dict.fromkeys(p.strip() for p in parts if p.strip()))
    return ()


def parse_rule(text: str, name: str) -> Rule | str:
    """The rule a file defines, or the sentence saying why it is skipped."""
    lines = text.splitlines()
    opens = bool(lines) and lines[0].rstrip() == "---"
    try:
        parsed = split_frontmatter(text)
    except yaml.YAMLError:
        return "its frontmatter is not valid YAML"
    if parsed is None:
        if opens:
            return "its frontmatter is not terminated"
        header: Any = None
        body = text
    else:
        header, body = parsed
    if header is None:
        header = {}
    if not isinstance(header, dict):
        return "its frontmatter is not a mapping"
    if not _survives_json(header):
        return "its frontmatter is not representable as JSON"

    trigger = header.get("trigger")
    if trigger is not None:
        trigger = trigger.lower() if isinstance(trigger, str) else str(trigger)
        if trigger not in TRIGGERS:
            return (
                f"trigger {str(header['trigger'])!r} is not "
                "always_on, glob, model_decision or manual"
            )
    globs = _globs(header)
    if isinstance(globs, str):
        return globs

    description = header.get("description")
    if description is not None and not isinstance(description, str):
        return "description is not a string"
    description = " ".join(description.split()) if description else None
    if not description:
        description = _heading(body.encode("utf-8"))

    always = header.get("alwaysApply")
    if trigger is None:
        if always is True:
            trigger = "always_on"
        elif globs:
            trigger = "glob"
        elif always is False:
            trigger = "model_decision" if description else "manual"
        else:
            trigger = "always_on"
    if trigger == "glob" and not globs:
        return "trigger glob needs globs"
    if trigger == "model_decision" and not description:
        return "trigger model_decision needs a description"
    return Rule(name, trigger, globs if trigger == "glob" else (), description, header)


def rule_meta(rule: Rule) -> dict[str, dict[str, Any]]:
    """What a rule's row registers it by: ``{META_KEY: ...}``."""
    meta: dict[str, Any] = {
        "name": rule.name,
        "trigger": rule.trigger,
        "globs": list(rule.globs),
    }
    if rule.description is not None:
        meta["description"] = rule.description
    return {META_KEY: meta}
