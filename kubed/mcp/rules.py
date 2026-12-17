"""A plugin's rules: reading one rule file into its trigger, globs and description.

A rule is Markdown with an optional YAML header. Its trigger is ``always_on`` or
``glob``, the first that applies (RUL-4): a rule read by description is a skill, and one
a person names is a command.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import yaml
from fastmcp.server.extensions import MethodBinding, ServerExtension
from mcp_types import INVALID_PARAMS, PaginatedRequestParams, RequestParams
from pydantic import Field

from mcp.shared.exceptions import MCPError

from .agents import complete
from .prompts import _survives_json, split_frontmatter
from .skills import _heading

__all__ = [
    "EXTENSION_ID",
    "META_KEY",
    "TRIGGERS",
    "Rule",
    "RulesExtension",
    "entry",
    "parse_rule",
    "rule_meta",
]

EXTENSION_ID = "io.kubed/rules"
META_KEY = "io.kubed/rule"
TRIGGERS = ("always_on", "glob")
_SKIPPED_TRIGGERS = {"model_decision": "a skill", "manual": "a command"}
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
        if trigger in _SKIPPED_TRIGGERS:
            what = _SKIPPED_TRIGGERS[trigger]
            return f"trigger {trigger!r} is {what}: write it as one"
        if trigger not in TRIGGERS:
            return f"trigger {str(header['trigger'])!r} is not always_on or glob"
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
            what = "a skill" if description else "a command"
            return f"alwaysApply false with no globs is {what}: write it as one"
        else:
            trigger = "always_on"
    if trigger == "glob" and not globs:
        return "trigger glob needs globs"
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


def entry(rule: Rule, uri: str, data: bytes) -> dict[str, Any]:
    """A rule's entry in ``rules/list`` and ``rules/get`` (RUL-16): ``data`` is the
    bytes a read of ``uri`` returns, which its digest and size describe."""
    found: dict[str, Any] = {"uri": uri, "name": rule.name}
    if rule.description is not None:
        found["description"] = rule.description
    found["trigger"] = rule.trigger
    found["globs"] = list(rule.globs)
    found["frontmatter"] = copy.deepcopy(dict(rule.frontmatter))
    found["digest"] = "sha256:" + hashlib.sha256(data).hexdigest()
    found["size"] = len(data)
    return found


class GetRuleParams(RequestParams):
    uri: str = Field(min_length=1)


class RulesExtension(ServerExtension):
    """``rules/list`` and ``rules/get`` over entries by URI (RUL-15 to RUL-18).

    A subclass serves entries from elsewhere by overriding ``_entries()``.
    """

    identifier = EXTENSION_ID

    def __init__(self, entries: Mapping[str, Mapping] | None = None) -> None:
        self.entries: Mapping[str, Mapping] = entries if entries is not None else {}

    def settings(self) -> dict:
        return {}

    def methods(self) -> Sequence[MethodBinding]:
        return (
            MethodBinding("rules/list", PaginatedRequestParams, self.list_rules),
            MethodBinding("rules/get", GetRuleParams, self.get_rule),
        )

    def clone(self) -> RulesExtension:
        return type(self)(self.entries)

    async def _entries(self) -> Mapping[str, Mapping]:
        """The entries this request is served, by URI."""
        return self.entries

    async def list_rules(self, ctx: Any, params: PaginatedRequestParams) -> dict:
        if params.cursor is not None:
            # One page, so no cursor was ever issued.
            raise MCPError(code=INVALID_PARAMS, message="Invalid rules cursor")
        found = await self._entries()
        return complete(rules=[copy.deepcopy(dict(found[u])) for u in sorted(found)])

    async def get_rule(self, ctx: Any, params: GetRuleParams) -> dict:
        found = (await self._entries()).get(params.uri)
        if found is None:
            raise MCPError(
                code=INVALID_PARAMS,
                message=f"Unknown rule URI: {params.uri}",
                data={"uri": params.uri},
            )
        return complete(rule=copy.deepcopy(dict(found)))
