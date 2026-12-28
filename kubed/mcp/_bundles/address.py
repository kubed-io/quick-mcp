"""The address of an archive, as the request for its marketplace reached it (BND-4)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote

if TYPE_CHECKING:
    from starlette.requests import Request

# What RFC 3986 lets a query hold, beside the letters, digits and ``-._~`` that
# ``quote`` always keeps; ``%`` stays where it starts an escape.
_QUERY = "!$&'()*+,;=:@/?%"
_LONE_PERCENT = re.compile(rb"%(?![0-9A-Fa-f]{2})")
# What a segment of a path may hold (RFC 3986's pchar), beside what quote keeps.
_PATH = "!$&'()*+,;=:@/"
# Each is matched whole: a header that says more than this could name another place.
_SCHEME = re.compile(r"[Hh][Tt][Tt][Pp][Ss]?")
_HOST = re.compile(r"(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::([0-9]{1,5}))?")
_PREFIX = re.compile(r"|/|(?:/(?:[A-Za-z0-9._~!$&'()*+;=:@-]|%[0-9A-Fa-f]{2})+)+/?")


class BadAddress(ValueError):
    """A header the address is built from is malformed. The message names the header
    and never holds its value."""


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
    """The address of the routes below ``path`` that ``request`` was sent to, or
    ``BadAddress``."""
    # Not request.url, which is built from the Host header too.
    scheme = _scheme(request)
    host = _host(request)
    front = _front(request)
    query = _LONE_PERCENT.sub(b"%25", request.scope["query_string"])
    return Address(f"{scheme}://{host}{front}{path}", quote(query, safe=_QUERY))


def _first(request: Request, name: str) -> str | None:
    """The first value of the header ``name``, the one nearest the client, or None."""
    value = request.headers.get(name)
    return None if value is None else value.split(",", 1)[0].strip(" \t")


def _scheme(request: Request) -> str:
    value = _first(request, "x-forwarded-proto")
    if value is None:
        return request.scope["scheme"]
    if not _SCHEME.fullmatch(value):
        raise BadAddress("X-Forwarded-Proto is not http or https")
    return value.lower()


def _host(request: Request) -> str:
    name, value = "X-Forwarded-Host", _first(request, "x-forwarded-host")
    if value is None:
        name, value = "Host", _first(request, "host") or ""
    found = _HOST.fullmatch(value)
    if found is None or int(found[1] or 0) > 65535:
        raise BadAddress(f"{name} is not a host")
    return value


def _front(request: Request) -> str:
    """The path in front of the routes: the proxy's prefix, or else the server's root
    path, and then where the app is mounted below that."""
    root = request.scope.get("root_path", "")
    # Starlette's mounts add to root_path and leave the server's own here.
    server = request.scope.get("app_root_path", root)
    mount = quote(root.removeprefix(server), safe=_PATH)
    sent = _first(request, "x-forwarded-prefix")
    if not sent:
        # It is as the server was given it, and without a leading "/" it would
        # join onto the host.
        own = server.strip("/")
        return (f"/{quote(own, safe=_PATH)}" if own else "") + mount
    # A client that reads "%2E" as "." would climb out of the prefix too.
    if not _PREFIX.fullmatch(sent) or any(
        unquote(segment) in (".", "..") for segment in sent.split("/")
    ):
        raise BadAddress("X-Forwarded-Prefix is not a path")
    # It names all a proxy removed, the server's root path included.
    return sent.rstrip("/") + mount
