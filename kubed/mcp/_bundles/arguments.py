"""A command's arguments in Claude Code's form (BND-11)."""

from __future__ import annotations

import json
import re

import yaml

from ..prompts import PLACEHOLDER, parse_prompt, split_frontmatter


def local(text: str) -> str:
    """A command file's served ``text`` with its arguments as Claude Code reads them,
    or ``text`` itself when it has none to write."""
    try:
        prompt = parse_prompt(text, "command")
    except (ValueError, yaml.YAMLError):
        return text
    names = [argument.name for argument in prompt.arguments or []]
    if not names:
        return text
    body = split_frontmatter(text)[1]
    lines = text[: len(text) - len(body)].splitlines(keepends=True)
    end = next(n for n in range(1, len(lines)) if lines[n].rstrip() == "---")
    header = _header(
        "".join(lines[1:end]), names, "argument-hint" not in prompt.frontmatter
    )
    if header is None:
        return text
    return lines[0] + header + "".join(lines[end:]) + _body(body, names)


def _header(header: str, names: list[str], hinted: bool) -> str | None:
    """``header`` with its ``arguments`` as the list of ``names``, and with a hint when
    ``hinted``. Edited in place, so every other line stays as written (BND-12).

    None when the value is not written after its key, an alias or a merge key, as
    there is nothing there to replace."""
    root = yaml.compose(header)
    pairs = [(k, v) for k, v in root.value if k.value == "arguments"]
    if not pairs:
        return None
    key, value = pairs[-1]  # YAML reads the last of a repeated key
    start, end = key.end_mark.index, value.end_mark.index
    if value.start_mark.index < start:
        return None
    written = ": " + json.dumps(names, ensure_ascii=False)
    if hinted:
        hint = json.dumps(" ".join(f"[{name}]" for name in names), ensure_ascii=False)
        if root.flow_style:
            written += f', "argument-hint": {hint}'
        else:
            written += f"\n{' ' * key.start_mark.column}argument-hint: {hint}"
    # A block list ends where the next key starts, so what parts the two is kept.
    part = header[start:end]
    return header[:start] + written + part[len(part.rstrip()) :] + header[end:]


def _body(body: str, names: list[str]) -> str:
    """``body`` with each placeholder in its local form, and each ``$<name>`` that
    declaring the arguments would make Claude Code fill escaped."""
    declared = "|".join(map(re.escape, names))
    # What keeps Claude Code from ending a name there; its ``\w`` is ASCII.
    runs_on = r"[\[A-Za-z0-9_]"
    either = rf"{PLACEHOLDER.pattern}|(?<!\\)\$(?:{declared})(?!{runs_on})"

    def written(match: re.Match[str]) -> str:
        name = match.group(1)
        if name is None:
            return "\\" + match.group()
        after = body[match.end() : match.end() + 1]
        if len(names) == 1:
            if after != "[":
                return "$ARGUMENTS"
        elif not name.startswith("ARGUMENTS") and not re.match(runs_on, after):
            return f"${name}"
        return f"$ARGUMENTS[{names.index(name)}]"

    # One pass, so nothing written is read again.
    return re.sub(either, written, body)
