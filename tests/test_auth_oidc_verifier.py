"""`OidcVerifier`: which JWTs from the issuer get in, through the interface FastMCP calls."""

from __future__ import annotations

import time

import pytest
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from jwks import Issuer, issuer_fixture  # noqa: F401

from kubed.mcp._oidc import OidcVerifier
from kubed.mcp.auth import OidcSettings

OTHER = "https://other.example.com"


def _verifier(issuer: Issuer, **items) -> OidcVerifier:
    return OidcVerifier(OidcSettings(**issuer.oidc(**items)))


async def test_a_valid_jwt_gets_in(issuer: Issuer) -> None:  # AUTH-7, AUTH-10
    found = await _verifier(issuer).verify_token(issuer.mint())
    assert found is not None
    assert (found.principal.kind, found.principal.subject) == ("oidc", "6b0f")


@pytest.mark.parametrize(
    "mint",
    [
        pytest.param(lambda i: i.mint(keys=RSAKeyPair.generate()), id="another-key"),
        pytest.param(lambda i: i.mint(issuer=OTHER), id="another-issuer"),
        pytest.param(lambda i: i.mint(audience=OTHER), id="another-audience"),
        pytest.param(lambda i: i.mint(expires_in_seconds=-60), id="expired"),
        pytest.param(
            lambda i: i.mint(claims={"nbf": int(time.time()) + 120}), id="nbf-ahead"
        ),
        pytest.param(
            lambda i: i.mint_raw(
                {
                    "sub": "6b0f",
                    "iss": i.issuer,
                    "aud": i.audience,
                    "exp": int(time.time()) + 300,
                },
                alg="RS384",
            ),
            id="rs384",
        ),
    ],
)
async def test_fastmcp_refuses(issuer: Issuer, mint) -> None:  # AUTH-7
    assert await _verifier(issuer).verify_token(mint(issuer)) is None


async def test_aud_as_a_list(issuer: Issuer) -> None:  # AUTH-7
    verifier = _verifier(issuer)
    holds = issuer.mint(audience=[OTHER, issuer.audience])
    assert await verifier.verify_token(holds) is not None
    assert await verifier.verify_token(issuer.mint(audience=[OTHER])) is None
