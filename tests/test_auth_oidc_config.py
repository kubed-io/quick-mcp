"""The `oidc` section: what turns OIDC sign-in on, and what a server must set beside it."""

from __future__ import annotations

import pytest

from kubed.mcp import ConfigError, Field, Source, config, load_config
from kubed.mcp.auth import OidcSettings

ISSUER = "https://id.example.com/realms/x"
AUDIENCE = "https://mcp.example.com"
JWKS = "https://id.example.com/realms/x/certs"
THREE = {"OIDC_ISSUER": ISSUER, "OIDC_AUDIENCE": AUDIENCE, "OIDC_JWKS_URI": JWKS}


@config("oidc")
class Extended(OidcSettings):
    extra: str = Field("", doc="A server's own item.")


def test_the_five_items_load_from_env_and_flags() -> None:  # AUTH-4
    environ = {**THREE, "OIDC_ROLES": " admin , ,mcp ", "OIDC_ROLES_CLAIM": "a.b"}
    oidc = load_config(sections=[OidcSettings], environ=environ).config.oidc
    assert (oidc.issuer, oidc.audience, oidc.jwks_uri) == (ISSUER, AUDIENCE, JWKS)
    assert oidc.roles == ["admin", "mcp"]
    assert oidc.roles_claim == "a.b"

    argv = [
        "--oidc-issuer",
        ISSUER,
        "--oidc-audience",
        AUDIENCE,
        "--oidc-jwks-uri",
        JWKS,
        "--oidc-roles",
        "mcp,ops",
        "--oidc-roles-claim",
        "groups",
    ]
    loaded = load_config(sections=[OidcSettings], environ={}, argv=argv)
    oidc = loaded.config.oidc
    assert (oidc.issuer, oidc.audience, oidc.jwks_uri) == (ISSUER, AUDIENCE, JWKS)
    assert (oidc.roles, oidc.roles_claim) == (["mcp", "ops"], "groups")
    assert loaded.sources["oidc.roles"] == Source("arg", "--oidc-roles")

    unset = load_config(sections=[OidcSettings], environ={}).config.oidc
    assert (unset.issuer, unset.roles, unset.roles_claim) == (None, [], "roles")


@pytest.mark.parametrize(
    ("var", "path"),
    [
        ("OIDC_ISSUER", "oidc.issuer"),
        ("OIDC_JWKS_URI", "oidc.jwks_uri"),
    ],
)
def test_issuer_and_jwks_uri_must_be_http_urls(var: str, path: str) -> None:  # AUTH-4
    with pytest.raises(ConfigError, match=rf"  {path} \(env {var}\)"):
        load_config(
            sections=[OidcSettings], environ={**THREE, var: "ftp://id.example.com"}
        )


@pytest.mark.parametrize(
    "given",
    [
        ("OIDC_ISSUER",),
        ("OIDC_AUDIENCE",),
        ("OIDC_JWKS_URI",),
        ("OIDC_ISSUER", "OIDC_AUDIENCE"),
        ("OIDC_ISSUER", "OIDC_JWKS_URI"),
        ("OIDC_AUDIENCE", "OIDC_JWKS_URI"),
    ],
)
def test_a_half_set_section_names_each_missing_item(given) -> None:  # AUTH-4, CFG-14
    paths = {"OIDC_ISSUER": "oidc.issuer", "OIDC_AUDIENCE": "oidc.audience"}
    paths["OIDC_JWKS_URI"] = "oidc.jwks_uri"
    with pytest.raises(ConfigError) as raised:
        load_config(sections=[OidcSettings], environ={v: THREE[v] for v in given})
    text = str(raised.value)
    for var, path in paths.items():
        assert (path in text) is (var not in given), text


def test_an_empty_audience_in_code_is_missing() -> None:  # AUTH-4
    mapping = {"issuer": ISSUER, "audience": "", "jwks_uri": JWKS}
    with pytest.raises(ConfigError, match=r"missing oidc\.audience:"):
        load_config(sections=[OidcSettings], config={"oidc": mapping})


def test_roles_alone_stop_nothing() -> None:  # AUTH-4
    environ = {"OIDC_ROLES": "mcp", "OIDC_ROLES_CLAIM": "groups"}
    oidc = load_config(sections=[OidcSettings], environ=environ).config.oidc
    assert (oidc.issuer, oidc.roles) == (None, ["mcp"])


def test_a_subclass_adds_a_field() -> None:  # AUTH-2, CFG-3
    mapping = {"issuer": ISSUER, "audience": AUDIENCE, "jwks_uri": JWKS, "extra": "x"}
    oidc = load_config(sections=[Extended], config={"oidc": mapping}).config.oidc
    assert isinstance(oidc, Extended)
    assert (oidc.issuer, oidc.extra) == (ISSUER, "x")

    with pytest.raises(ConfigError, match=r"oidc\.jwks_uri"):
        load_config(
            sections=[Extended],
            config={"oidc": {"issuer": ISSUER, "audience": AUDIENCE}},
        )
