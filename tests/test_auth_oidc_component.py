"""`OidcAuth`: what it sets `mcp.auth` to, alone or beside `TokenAuth`."""

from __future__ import annotations

import pytest

from kubed.mcp import Field, QuickMCP, config
from kubed.mcp._oidc import OidcVerifier
from kubed.mcp.auth import MultiAuth, OidcAuth, OidcSettings, TokenAuth

TOKEN = {"AUTH_TOKEN": "s3cret"}
OIDC = {
    "OIDC_ISSUER": "https://id.example.com",
    "OIDC_AUDIENCE": "https://mcp.example.com",
    "OIDC_JWKS_URI": "https://id.example.com/certs",
}


@pytest.mark.parametrize("both", [[TokenAuth, OidcAuth], [OidcAuth, TokenAuth]])
@pytest.mark.parametrize(
    ("environ", "verifiers"),
    [
        ({**TOKEN, **OIDC}, ["_TokenVerifier", "OidcVerifier"]),
        (TOKEN, ["_TokenVerifier"]),
        (OIDC, ["OidcVerifier"]),
        ({}, []),
    ],
)
def test_both_make_one_multiauth_token_first(both, environ, verifiers) -> None:
    # AUTH-5
    auth = QuickMCP("t", components=[k() for k in both], environ=environ).auth
    if len(verifiers) > 1:
        assert isinstance(auth, MultiAuth)
        assert [type(v).__name__ for v in auth.verifiers] == verifiers
    else:
        assert ([type(auth).__name__] if auth else []) == verifiers


def test_oidc_alone_sets_its_verifier() -> None:  # AUTH-2, AUTH-5
    assert isinstance(
        QuickMCP("t", components=[OidcAuth()], environ=OIDC).auth, OidcVerifier
    )
    assert QuickMCP("t", components=[OidcAuth()], environ={}).auth is None


def test_a_subclassed_section_reaches_the_component() -> None:  # AUTH-2, CFG-3
    @config("oidc")
    class Extended(OidcSettings):
        extra: str = Field("", doc="A server's own item.")

    mcp = QuickMCP("t", sections=[Extended], components=[OidcAuth()], environ=OIDC)
    assert isinstance(mcp.config.oidc, Extended)
    assert isinstance(mcp.auth, OidcVerifier)
