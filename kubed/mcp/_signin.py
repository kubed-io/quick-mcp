"""The server's sign-in: the token verifier and the record its components share.

Private, and free to import FastMCP: ``kubed.mcp.auth`` imports it inside a function.
"""

from __future__ import annotations

import hmac
import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from fastmcp.server.auth import AccessToken, TokenVerifier
from pydantic import Field, SecretStr

from .auth import Principal

if TYPE_CHECKING:
    from .app import QuickMCP
    from .components import Component
    from .container import Container

ANONYMOUS = Principal("anonymous", "anonymous")
ADMIN = Principal("token", "admin")


class _Signed(AccessToken):
    """What the verifier hands FastMCP: the access token, carrying who signed in."""

    # The bearer is a secret: out of every repr.
    token: str = Field(repr=False)
    principal: Principal


class _TokenVerifier(TokenVerifier):
    def __init__(self, token: SecretStr) -> None:
        super().__init__()
        self._token = token

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    async def verify_token(self, token: str) -> _Signed | None:
        if not token.isascii():
            return None
        expected = self._token.get_secret_value().encode()
        if not hmac.compare_digest(token.encode(), expected):
            return None
        return _Signed(
            token=token,
            client_id=ADMIN.subject,
            scopes=[],
            expires_at=None,
            subject=ADMIN.subject,
            claims={"sub": ADMIN.subject},
            principal=ADMIN,
        )


@dataclass
class _SignIn:
    """The sign-in kinds a server has set, and the components that joined, in order.

    ``joined`` is every kind a component joined, set or not; ``kinds`` only those set.
    """

    kinds: set[str] = field(default_factory=set)
    components: list[Component] = field(default_factory=list)
    joined: set[str] = field(default_factory=set)
    verifiers: list[TokenVerifier] = field(default_factory=list)


_RECORDS: weakref.WeakKeyDictionary[Container, _SignIn] = weakref.WeakKeyDictionary()


def record(container: Container) -> _SignIn | None:
    return _RECORDS.get(container)


def join(
    mcp: QuickMCP, component: Component, kind: str, verifier: TokenVerifier | None
) -> None:
    """Add ``component`` to the server's record; its verifier becomes ``mcp.auth``."""
    name = type(component).__name__
    found = _RECORDS.get(mcp._container)
    if found is not None and kind in found.joined:
        joined = ", ".join(type(c).__name__ for c in found.components)
        raise ValueError(f"{name} is a second {kind} sign-in, beside {joined}")
    if (
        verifier is not None
        and mcp.auth is not None
        and (found is None or not any(mcp.auth is v for v in found.verifiers))
    ):
        raise ValueError(
            f"{name} is set, but mcp.auth is already a {type(mcp.auth).__name__}"
        )
    if found is None:
        found = _RECORDS[mcp._container] = _SignIn()
    found.components.append(component)
    found.joined.add(kind)
    if verifier is not None:
        found.kinds.add(kind)
        found.verifiers.append(verifier)
        mcp.auth = verifier
