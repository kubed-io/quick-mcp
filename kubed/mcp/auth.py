"""Auth for a server: the providers, the verifiers and the caller's token.

Re-exported from FastMCP as the same objects, each resolved on first use, so importing
this module loads no FastMCP.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from importlib import import_module
from typing import TYPE_CHECKING, Literal, cast

from pydantic import SecretStr, field_validator

from ._config import Config, Field, config
from .components import Component

if TYPE_CHECKING:
    from fastmcp.server.auth import (
        AccessToken,
        AuthProvider,
        JWTVerifier,
        MultiAuth,
        TokenVerifier,
    )
    from fastmcp.server.dependencies import get_access_token
    from pydantic import BaseModel

    from .app import QuickMCP

__all__ = [
    "AccessToken",
    "AuthProvider",
    "AuthSettings",
    "JWTVerifier",
    "MultiAuth",
    "Principal",
    "TokenAuth",
    "TokenVerifier",
    "get_access_token",
    "principal",
]

_LAZY = {
    "AccessToken": "fastmcp.server.auth",
    "AuthProvider": "fastmcp.server.auth",
    "JWTVerifier": "fastmcp.server.auth",
    "MultiAuth": "fastmcp.server.auth",
    "TokenVerifier": "fastmcp.server.auth",
    "get_access_token": "fastmcp.server.dependencies",
}


_RESERVED = {"anonymous": "anonymous", "token": "admin"}


@dataclass(frozen=True, slots=True)
class Principal:
    """The caller of a request: who it is, and whether it is an admin.

    `anonymous` and `token` are admins, each with the one subject it can have.
    An `oidc` principal is never an admin, and may not take either of those subjects.
    """

    kind: Literal["anonymous", "token", "oidc"]
    subject: str
    username: str | None = None
    roles: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.subject, str):
            raise ValueError("a principal's subject is a str")
        if isinstance(self.roles, str) or not isinstance(self.roles, Iterable):
            raise ValueError("a principal's roles are a tuple of str, not one str")
        object.__setattr__(self, "roles", tuple(self.roles))
        if not all(isinstance(role, str) for role in self.roles):
            raise ValueError("a principal's roles are each a str")
        if self.kind in _RESERVED:
            if self.subject != _RESERVED[self.kind]:
                raise ValueError(
                    f"a {self.kind} principal's subject is {_RESERVED[self.kind]!r}"
                )
            if self.username is not None or self.roles:
                raise ValueError(f"a {self.kind} principal has no username or roles")
        elif self.kind == "oidc":
            if not self.subject:
                raise ValueError("an oidc principal needs a non-empty subject")
            if self.subject in _RESERVED.values():
                raise ValueError(
                    f"{self.subject!r} is the subject of another kind of principal"
                )
        else:
            raise ValueError(
                f"a principal's kind is anonymous, token or oidc, not {self.kind!r}"
            )

    @property
    def admin(self) -> bool:
        return self.kind != "oidc"


@config("auth")
class AuthSettings(Config):
    """The server's sign-in: the one token that makes every caller an admin."""

    token: SecretStr | None = Field(
        None,
        doc="The bearer token an admin caller sends; none leaves the server open.",
        env="AUTH_TOKEN",
        arg="--auth-token",
    )

    @field_validator("token")
    @classmethod
    def _not_empty(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value():
            raise ValueError("the token is empty: leave it unset for no token")
        return value


class TokenAuth(Component):
    """Signs a server in with one token: a bearer equal to ``auth.token`` is admin."""

    section = AuthSettings

    def register(self, mcp: QuickMCP, section: BaseModel | None) -> None:
        from . import _signin

        self._mcp = mcp
        token = cast(AuthSettings, section).token
        _signin.join(
            mcp, self, "token", None if token is None else _signin._TokenVerifier(token)
        )

    async def start(self, section: BaseModel | None) -> None:
        from . import _signin

        _signin.started(self._mcp, self)


def principal() -> Principal | None:
    """The caller of the request being served, wherever it is served from.

    A tool, a resource, a prompt or a route's handler gets its caller: the anonymous
    principal on stdio, through an in-memory client, and over HTTP on a server with no
    auth. Over HTTP on a server with auth, a route that isn't checked gets None when its
    bearer isn't one the sign-in lets in. A ``work`` function, which runs for no caller,
    gets None. A server with no sign-in component raises ``LookupError``; outside any
    request to a QuickMCP, ``RuntimeError``.
    """
    from . import _signin

    return _signin.current()


# Hidden from type checkers, so an unknown name stays an error to them.
if not TYPE_CHECKING:

    def __getattr__(name: str) -> object:
        module = _LAZY.get(name)
        if module is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        value = getattr(import_module(module), name)
        globals()[name] = value
        return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
