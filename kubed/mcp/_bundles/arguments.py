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

    None when it cannot be done there: the value is not written after its key, an alias
    or a merge key, or the edit would change what the header says."""
    root = yaml.compose(header)
    pairs = [(k, v) for k, v in root.value if k.value == "arguments"]
    if not pairs:
        return None
    key, value = pairs[-1]  # YAML reads the last of a repeated key
    start = key.end_mark.index
    if value.start_mark.index < start:
        return None
    written = ": " + json.dumps(names, ensure_ascii=False)
    said = {**yaml.safe_load(header), "arguments": names}
    if hinted:
        said["argument-hint"] = " ".join(f"[{name}]" for name in names)
        hint = json.dumps(said["argument-hint"], ensure_ascii=False)
        if root.flow_style:
            written += f', "argument-hint": {hint}'
        else:
            written += f"\n{' ' * key.start_mark.column}argument-hint: {hint}"
    # A block list's own end is past the comments after it, so the cut is at its last
    # token: a comment is none.
    last = max(
        token.end_mark.index
        for token in yaml.scan(header)
        if start <= token.start_mark.index < value.end_mark.index
        and token.end_mark.index > token.start_mark.index
    )
    cut = start + len(header[start:last].rstrip())
    edited = header[:start] + written + header[cut:]
    try:
        return edited if yaml.safe_load(edited) == said else None
    except (yaml.YAMLError, RecursionError):  # a header that holds itself
        return None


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
