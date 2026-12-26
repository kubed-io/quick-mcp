"""OIDC sign-in: the verifier for JWTs from the issuer ``oidc`` names (AUTH-7).

Private, and free to import FastMCP: only ``OidcAuth.register`` and tests import it.
Lifted from selenium-flow's ``http/auth.py`` and ``principal.py``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from fastmcp.server.auth import JWTVerifier

from ._signin import _Signed, log
from .auth import _RESERVED, Principal

if TYPE_CHECKING:
    from .auth import OidcSettings

# What a JWT with no `sub` has in front of its `preferred_username` as a subject.
_FROM_USERNAME = "preferred_username:"


def roles_in(claims: Mapping[str, Any], roles_claim: str) -> tuple[str, ...]:
    """The strings in the list ``roles_claim`` walks to by its dots (AUTH-8)."""
    value: Any = claims
    for part in roles_claim.split("."):
        if not isinstance(value, Mapping):
            return ()
        value = value.get(part)
    if not isinstance(value, list):
        return ()
    return tuple(role for role in value if isinstance(role, str))


def subject_of(claims: Mapping[str, Any]) -> str | None:
    """The subject a JWT names, or None (AUTH-10)."""
    sub, name = claims.get("sub"), claims.get("preferred_username")
    if isinstance(sub, str) and sub:
        return sub
    if isinstance(name, str) and name:
        return _FROM_USERNAME + name
    return None


def reserved(sub: object) -> bool:
    """Whether a ``sub`` is a subject another caller has (AUTH-10)."""
    return isinstance(sub, str) and (
        sub in _RESERVED.values() or sub.startswith(_FROM_USERNAME)
    )


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _refuse(reason: str, claims: Mapping[str, Any]) -> None:
    # The sub alone: no other claim, and never the JWT (AUTH-14).
    sub = claims.get("sub")
    log.info(
        "JWT refused for sub %r: %s", sub if isinstance(sub, str) else None, reason
    )


class OidcVerifier(JWTVerifier):
    """A JWT from the configured issuer. FastMCP checks it first (signature, ``iss``,
    ``aud``, an ``exp`` passed, an ``nbf`` ahead); this makes the rest of AUTH-7's
    checks, then the caller of it."""

    def __init__(self, oidc: OidcSettings) -> None:
        super().__init__(
            jwks_uri=oidc.jwks_uri,
            issuer=oidc.issuer,
            audience=oidc.audience,
            algorithm="RS256",
            # FastMCP's own refetch floor off: AUTH-9's is the only one.
            jwks_refresh_interval=0,
        )
        self._roles = frozenset(oidc.roles)
        self._roles_claim = oidc.roles_claim

    async def verify_token(self, token: str) -> _Signed | None:
        verified = await super().verify_token(token)
        if verified is None:
            return None
        claims = verified.claims
        # FastMCP checks exp only when it is there, and nbf only when it compares.
        if not _number(claims.get("exp")):
            return _refuse("no numeric exp", claims)
        nbf = claims.get("nbf")
        if nbf is not None and not _number(nbf):
            return _refuse("nbf not numeric or in the future", claims)
        subject = subject_of(claims)
        if subject is None:
            return _refuse("no sub or preferred_username", claims)
        if reserved(claims.get("sub")):
            return _refuse("sub is reserved", claims)
        roles = roles_in(claims, self._roles_claim)
        if self._roles and self._roles.isdisjoint(roles):
            return _refuse("no allowed role", claims)
        name = claims.get("preferred_username")
        username = name if isinstance(name, str) else None
        principal = Principal("oidc", subject, username, roles)
        return _Signed(**verified.model_dump(), principal=principal)
