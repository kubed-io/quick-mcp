"""The address of an archive, as the request for its marketplace reached it (BND-4)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote

if TYPE_CHECKING:
    from starlette.requests import Request

# What RFC 3986 lets a query hold, beside the letters, digits and ``-._~`` that
# ``quote`` always keeps; ``%`` stays where it starts an escape.
_QUERY = "!$&'()*+,;=:@/?%"
_LONE_PERCENT = re.compile(rb"%(?![0-9A-Fa-f]{2})")


@dataclass(frozen=True)
class Address:
    """Where a request found the bundle routes: ``base`` is the scheme, host and path
    before ``/<library>``, and ``query`` the request's."""

    base: str
    query: str

    def archive(self, library: str, plugin: str) -> str:
        """The URL of ``plugin``'s archive. Both names keep Claude Code's name rule,
        so neither needs quoting."""
        url = f"{self.base}/{library}/{plugin}.zip"
        return f"{url}?{self.query}" if self.query else url


def of(request: Request, path: str) -> Address:
    """The address of the routes below ``path`` that ``request`` was sent to."""
    # Not request.url, which is built from the Host header too.
    scheme = request.scope["scheme"]
    host = request.headers.get("host", "")
    query = _LONE_PERCENT.sub(b"%25", request.scope["query_string"])
    return Address(f"{scheme}://{host}{path}", quote(query, safe=_QUERY))
