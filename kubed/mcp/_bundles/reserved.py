"""The marketplace names Claude Code reserves (BND-5).

No endpoint gives them. These are copied from
https://code.claude.com/docs/en/plugins/marketplace-reference and from the Claude Code
2.1.358 binary, where ``marketplace add`` refuses them. A name added later is served
here, and Claude Code refuses it with its own message.
"""

from __future__ import annotations

import re

# Claude Code reads these without regard to case or trailing dots, and ``.`` as ``-``.
_OFFICIAL = frozenset(
    {
        "claude-code-marketplace",
        "claude-code-plugins",
        "claude-plugins-official",
        "anthropic-marketplace",
        "anthropic-plugins",
        "agent-skills",
        "anthropic-agent-skills",
        "life-sciences",
        "knowledge-work-plugins",
        "claude-for-legal",
        "claude-for-financial-services",
        "financial-services-plugins",
        "first-party-plugins",
        "claude-tag-plugins",
        "claude-community",
        "claude-plugins-community",
        "healthcare",
        "anthropic-plugin-directory",
        "claude-plugin-directory",
    }
)

# Without regard to case, and the prefix with ``.`` as ``-``.
_INTERNAL = frozenset(
    {"inline", "builtin", "skills-dir", "synced", "claude-plugin-test"}
)
_INTERNAL_PREFIX = "claudeai-"

# Exactly: a JavaScript object already has a property of each name.
_PROPERTIES = frozenset(
    {
        "constructor",
        "hasOwnProperty",
        "isPrototypeOf",
        "propertyIsEnumerable",
        "toLocaleString",
        "toString",
        "valueOf",
    }
)

# Claude Code's own pattern for a name that passes as an official one.
_PASSES_AS_OFFICIAL = re.compile(
    r"official[^a-z0-9]*(anthropic|claude)"
    r"|(anthropic|claude)[^a-z0-9]*official"
    r"|^(anthropic|claude)[^a-z0-9]*(marketplace|plugins|official|directory|directories)",
    re.IGNORECASE,
)


def reserved(name: str) -> bool:
    """Whether Claude Code refuses a marketplace called ``name``, which has passed
    ``routes.usable``."""
    lower = name.lower()
    return (
        lower.rstrip(".").replace(".", "-") in _OFFICIAL
        or lower in _INTERNAL
        or lower.replace(".", "-").startswith(_INTERNAL_PREFIX)
        or name in _PROPERTIES
        or _PASSES_AS_OFFICIAL.search(name) is not None
    )
