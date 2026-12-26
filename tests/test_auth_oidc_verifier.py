"""`OidcVerifier`: which JWTs from the issuer get in, through the interface FastMCP calls."""

from __future__ import annotations

import logging
import time

import pytest
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from jwks import Issuer, issuer_fixture  # noqa: F401

from kubed.mcp._oidc import OidcVerifier
from kubed.mcp.auth import OidcSettings

OTHER = "https://other.example.com"


def _verifier(issuer: Issuer, **items) -> OidcVerifier:
    return OidcVerifier(OidcSettings(**issuer.oidc(**items)))


def _raw(issuer: Issuer, **claims) -> str:
    """A JWT holding exactly these claims beside a good ``iss`` and ``aud``: a claim
    given as None is left out."""
    base = {"sub": "6b0f", "iss": issuer.issuer, "aud": issuer.audience}
    found = base | {"exp": int(time.time()) + 300} | claims
    return issuer.mint_raw({k: v for k, v in found.items() if v is not None})


def _ours(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "kubed.mcp.auth"]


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


@pytest.mark.parametrize(
    ("exp", "line"),
    [
        (None, "JWT refused for sub '6b0f': no numeric exp"),
        ("9999999999", None),  # FastMCP's own refusal (decision 1 of the plan)
        (True, None),
    ],
)
async def test_exp_must_be_a_number(issuer: Issuer, exp, line, caplog) -> None:
    # AUTH-7, AUTH-14
    with caplog.at_level(logging.INFO, logger="kubed.mcp.auth"):
        assert await _verifier(issuer).verify_token(_raw(issuer, exp=exp)) is None
    assert _ours(caplog) == ([line] if line else [])


@pytest.mark.parametrize(
    ("nbf", "line"),
    [
        (True, "JWT refused for sub '6b0f': nbf not numeric or in the future"),
        (False, "JWT refused for sub '6b0f': nbf not numeric or in the future"),
        ("0", None),
    ],
)
async def test_nbf_must_be_a_number(issuer: Issuer, nbf, line, caplog) -> None:
    # AUTH-7, AUTH-14
    verifier = _verifier(issuer)
    with caplog.at_level(logging.INFO, logger="kubed.mcp.auth"):
        assert await verifier.verify_token(_raw(issuer, nbf=nbf)) is None
    assert _ours(caplog) == ([line] if line else [])
    soon = _raw(issuer, nbf=int(time.time()) + 10)  # inside FastMCP's 30 s
    assert await verifier.verify_token(soon) is not None


@pytest.mark.parametrize(
    ("claims", "subject", "username"),
    [
        ({"sub": "6b0f"}, "6b0f", None),
        (
            {"sub": None, "preferred_username": "alice"},
            "preferred_username:alice",
            "alice",
        ),
        (
            {"sub": "", "preferred_username": "alice"},
            "preferred_username:alice",
            "alice",
        ),
        ({"sub": "6b0f", "preferred_username": 7}, "6b0f", None),
        ({"sub": "6b0f", "preferred_username": ""}, "6b0f", ""),
    ],
)
async def test_the_subject(issuer: Issuer, claims, subject, username) -> None:
    # AUTH-10
    found = await _verifier(issuer).verify_token(_raw(issuer, **claims))
    assert (found.principal.subject, found.principal.username) == (subject, username)


@pytest.mark.parametrize(
    ("claims", "line"),
    [
        ({"sub": None}, "JWT refused for sub None: no sub or preferred_username"),
        ({"sub": 7, "preferred_username": "alice"}, None),  # FastMCP's own refusal
        (
            {"sub": "", "preferred_username": ""},
            "JWT refused for sub '': no sub or preferred_username",
        ),
        ({"sub": "anonymous"}, "JWT refused for sub 'anonymous': sub is reserved"),
        ({"sub": "admin"}, "JWT refused for sub 'admin': sub is reserved"),
        (
            {"sub": "preferred_username:alice"},
            "JWT refused for sub 'preferred_username:alice': sub is reserved",
        ),
    ],
)
async def test_no_subject_or_a_reserved_sub_is_refused(
    issuer: Issuer, claims, line, caplog
) -> None:  # AUTH-7, AUTH-10, AUTH-14
    with caplog.at_level(logging.INFO, logger="kubed.mcp.auth"):
        assert await _verifier(issuer).verify_token(_raw(issuer, **claims)) is None
    assert _ours(caplog) == ([line] if line else [])


@pytest.mark.parametrize(
    ("claims", "roles"),
    [
        ({"realm_access": {"roles": ["mcp", 3]}}, ("mcp",)),
        ({"realm_access": {}}, ()),
        ({"realm_access": {"roles": "mcp"}}, ()),
        ({"realm_access": {"roles": {"mcp": True}}}, ()),
        ({"realm_access": "roles"}, ()),
    ],
)
async def test_roles_by_a_dotted_path(issuer: Issuer, claims, roles) -> None:  # AUTH-8
    verifier = _verifier(issuer, roles_claim="realm_access.roles")
    found = await verifier.verify_token(_raw(issuer, **claims))
    assert found.principal.roles == roles


async def test_a_string_of_roles_holds_no_allowed_role(issuer: Issuer) -> None:
    # AUTH-7, AUTH-8: review focus 4
    verifier = _verifier(issuer, roles=["mcp"])
    assert await verifier.verify_token(_raw(issuer, roles="mcp")) is None


async def test_a_missing_role_is_refused(issuer: Issuer, caplog) -> None:  # AUTH-7
    verifier = _verifier(issuer, roles=["mcp"])
    with caplog.at_level(logging.INFO, logger="kubed.mcp.auth"):
        assert await verifier.verify_token(_raw(issuer, roles=["viewer"])) is None
    assert _ours(caplog) == ["JWT refused for sub '6b0f': no allowed role"]
    found = await verifier.verify_token(_raw(issuer, roles=["viewer", "mcp"]))
    assert found.principal.roles == ("viewer", "mcp")
    assert await _verifier(issuer).verify_token(_raw(issuer)) is not None


async def test_a_refusal_line_holds_no_other_claim(issuer: Issuer, caplog) -> None:
    # AUTH-14
    jwt = _raw(
        issuer, roles=["viewer"], preferred_username="alice", email="a@b.example"
    )
    with caplog.at_level(logging.DEBUG):
        await _verifier(issuer, roles=["mcp"]).verify_token(jwt)
    [record] = [r for r in caplog.records if r.name == "kubed.mcp.auth"]
    assert record.levelno == logging.INFO
    text = record.getMessage()
    for held in ("viewer", "alice", "a@b.example", issuer.issuer, issuer.audience):
        assert held not in text
    for record in caplog.records:
        assert jwt.rsplit(".", 1)[1] not in record.getMessage()


async def test_the_jwt_is_in_no_repr(issuer: Issuer) -> None:  # AUTH-14
    jwt = issuer.mint()
    verifier = _verifier(issuer)
    found = await verifier.verify_token(jwt)
    signature = jwt.rsplit(".", 1)[1]
    for shown in (found, found.principal, verifier):
        for text in (repr(shown), str(shown)):
            assert signature not in text
