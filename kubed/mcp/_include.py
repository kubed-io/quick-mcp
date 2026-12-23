"""`@` includes: what Claude Code inlines when it loads a SKILL.md or command body.

A line that is only ``@${CLAUDE_PLUGIN_ROOT}/<path>``, or
``@${CLAUDE_SKILL_DIR}/<path>`` in a skill, is that file's text (PLUG-87). It is
inlined when the plugin is read, before any rewriter sees the text, and one level deep
as Claude Code does: an include inside the included text stays as written. A line in a
fenced code block, inline code, a line with anything else on it and a bare ``@path``
are not includes. A file that is missing, outside the plugin root or not UTF-8 leaves
its line as written, and ``inline`` says why.
"""

from __future__ import annotations

import re
from collections.abc import Callable

# The whole line: spaces around the include, nothing else.
_LINE = re.compile(
    r"[ \t]*@\$\{(?P<var>CLAUDE_PLUGIN_ROOT|CLAUDE_SKILL_DIR)\}/(?P<path>\S+)[ \t]*"
)
# A CommonMark fence: up to three spaces, then three or more backticks or tildes. A
# backtick fence's info string holds no backtick.
_FENCE = re.compile(r" {0,3}(?P<fence>`{3,}(?=[^`]*$)|~{3,})")


def _body_start(lines: list[str]) -> int:
    """The index of the body's first line: after the YAML header, when there is one.

    The header opens on a first line that is ``---`` and ends at the next such line, as
    ``prompts.split_frontmatter`` reads it.
    """
    if not lines or lines[0].rstrip() != "---":
        return 0
    for n, line in enumerate(lines[1:], start=1):
        if line.rstrip() == "---":
            return n + 1
    return 0


def inline(
    text: str,
    read: Callable[[str, str], str],
) -> tuple[str, list[tuple[str, str]]]:
    """``text`` with each include line of its body replaced by the file's text, and
    each include left as written with the reason.

    ``read(var, path)`` gives the file's text for ``@${var}/path``, or raises
    ``LookupError`` with the reason it cannot. The file's text replaces the line less
    one trailing newline, and the line's own ending stays.
    """
    lines = text.splitlines(keepends=True)
    fence: str | None = None
    out = lines[: _body_start(lines)]
    left: list[tuple[str, str]] = []
    for line in lines[len(out) :]:
        content = line.rstrip("\r\n")
        if fence is not None:
            closing = _FENCE.match(content)
            if (
                closing
                and closing["fence"][0] == fence[0]
                and len(closing["fence"]) >= len(fence)
                and not content[closing.end() :].strip()
            ):
                fence = None
            out.append(line)
            continue
        if opening := _FENCE.match(content):
            fence = opening["fence"]
            out.append(line)
            continue
        match = _LINE.fullmatch(content)
        if match is None:
            out.append(line)
            continue
        try:
            included = read(match["var"], match["path"])
        except LookupError as exc:
            left.append((content.strip(), str(exc)))
            out.append(line)
            continue
        out.append(included.removesuffix("\n") + line[len(content) :])
    return "".join(out), left
