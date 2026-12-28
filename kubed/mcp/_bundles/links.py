"""The links an archive translates: each address one of its files is served at, and the
file's path in the archive (BND-10). Every form shares them; a form says only how a path
is written where the link is."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .. import gateway, skills
from .contents import shipped

if TYPE_CHECKING:
    from .contents import Contents
    from .extra import Extra

# An address starts where no scheme character is before it, and ends where no more of a
# path follows: a full stop ends it unless more of a name comes after.
_BEFORE = r"(?<![A-Za-z0-9+.-])"
_AFTER = r"(?![A-Za-z0-9_~%/-]|\.[A-Za-z0-9])"


@dataclass(frozen=True)
class Links:
    """Each served address of a file in the archive, by exact text, to its path."""

    paths: Mapping[str, str]
    pattern: re.Pattern[str] | None

    def write(self, text: str, written: Callable[[str], str]) -> str:
        """``text`` with each address replaced by ``written(path)``."""
        if self.pattern is None:
            return text
        return self.pattern.sub(lambda found: written(self.paths[found[0]]), text)


def links(
    contents: Contents,
    path_of: Callable[[str, str], str],
    extra: Mapping[str, Extra] | None = None,
) -> Links:
    """The links of ``contents``, ``path_of(skill name, file)`` being where the form
    lays a skill's file out, and ``extra`` the extra files by the path each was placed
    at. Each is mapped in its plain form, and in the request's gateway form when it has
    a prefix (GW-13). One address at two paths is the first of them."""
    paths: dict[str, str] = {}

    def add(address: str, path: str) -> None:
        paths.setdefault(address, path)
        if contents.prefix is not None:
            served = gateway._write(address, contents.prefix, contents.schemes)
            paths.setdefault(served, path)

    # The plugin's own files go first, so no extra file takes a link from one.
    for name, (key, skill) in contents.skills.items():
        for file in shipped(skill):
            add(skills._file_uri(key, file), path_of(name, file))
    for path, found in (extra or {}).items():
        add(found.uri, path)
    if not paths:
        return Links(paths, None)
    # Longest first, so of two addresses one starts the other, the whole one is taken.
    found = "|".join(re.escape(a) for a in sorted(paths, key=len, reverse=True))
    return Links(paths, re.compile(f"{_BEFORE}(?:{found}){_AFTER}"))
