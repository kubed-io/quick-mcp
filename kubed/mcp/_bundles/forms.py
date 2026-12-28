"""The plugin forms an archive is written in, and which one a request gets."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from .claude import Claude

if TYPE_CHECKING:
    from starlette.requests import Request

    from .contents import Contents


class Form(Protocol):
    """A client's plugin form: the members of one plugin's archive."""

    name: str

    def members(self, contents: Contents) -> dict[str, bytes]: ...


CLAUDE = Claude.name

FORMS: dict[str, Form] = {CLAUDE: Claude()}


def pick(request: Request) -> Form:
    """The form ``request`` is answered in: Claude Code's, the one form so far."""
    return FORMS[CLAUDE]
