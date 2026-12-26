"""OIDC sign-in: the verifier for JWTs from the issuer ``oidc`` names (AUTH-7).

Private, and free to import FastMCP: only ``OidcAuth.register`` and tests import it.
Lifted from selenium-flow's ``http/auth.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastmcp.server.auth import JWTVerifier

from ._signin import _Signed
from .auth import Principal

if TYPE_CHECKING:
    from .auth import OidcSettings


class OidcVerifier(JWTVerifier):
    """A JWT from the configured issuer. FastMCP checks it first (signature, ``iss``,
    ``aud``, an ``exp`` passed, an ``nbf`` ahead); this makes the caller of it."""

    def __init__(self, oidc: OidcSettings) -> None:
        super().__init__(
            jwks_uri=oidc.jwks_uri,
            issuer=oidc.issuer,
            audience=oidc.audience,
            algorithm="RS256",
            # FastMCP's own refetch floor off: AUTH-9's is the only one.
            jwks_refresh_interval=0,
        )

    async def verify_token(self, token: str) -> _Signed | None:
        verified = await super().verify_token(token)
        if verified is None:
            return None
        principal = Principal("oidc", verified.claims["sub"])
        return _Signed(**verified.model_dump(), principal=principal)
