"""The caller a server's sign-in hands to tools and routes."""

from __future__ import annotations

import dataclasses

import pytest
from fastmcp.server.auth import StaticTokenVerifier
from fastmcp.utilities.tests import asgi_server

from kubed.mcp import ConfigError, Field, QuickMCP, Source, config, load_config
from kubed.mcp._config import _load
from kubed.mcp.auth import AuthSettings, Principal, TokenAuth


def test_the_anonymous_and_token_principals_are_admins() -> None:  # AUTH-10
    assert Principal("anonymous", "anonymous").admin is True
    assert Principal("token", "admin").admin is True
    assert Principal("oidc", "u-1").admin is False


def test_a_principal_is_frozen_and_hashable() -> None:  # AUTH-10
    principal = Principal("oidc", "u-1", roles=["r"])  # type: ignore[arg-type]
    with pytest.raises(dataclasses.FrozenInstanceError):
        principal.subject = "u-2"  # type: ignore[misc]
    assert principal.roles == ("r",)
    assert hash(principal) == hash(Principal("oidc", "u-1", roles=("r",)))


@pytest.mark.parametrize(
    "make",
    [
        lambda: Principal("anonymous", "admin"),
        lambda: Principal("token", "anonymous"),
        lambda: Principal("oidc", "admin"),
        lambda: Principal("oidc", "anonymous"),
        lambda: Principal("oidc", ""),
        lambda: Principal("ghost", "x"),  # type: ignore[arg-type]
        lambda: Principal("token", "admin", roles=("r",)),
        lambda: Principal("token", "admin", username="x"),
    ],
)
def test_a_principal_refuses_what_its_kind_cannot_be(make) -> None:  # AUTH-10
    with pytest.raises(ValueError):
        make()


def test_an_oidc_principal_may_be_named_by_its_preferred_username() -> None:  # AUTH-10
    principal = Principal("oidc", "preferred_username:ann", username="ann")
    assert principal.subject == "preferred_username:ann"


@pytest.mark.parametrize(
    ("environ", "argv", "source"),
    [
        ({"AUTH_TOKEN": "s3cret"}, [], Source("env", "AUTH_TOKEN")),
        ({}, ["--auth-token", "s3cret"], Source("arg", "--auth-token")),
    ],
)
def test_the_token_is_read_from_the_env_and_the_flag(
    environ, argv, source
) -> None:  # AUTH-3
    loaded = load_config(sections=[AuthSettings], environ=environ, argv=argv)
    assert loaded.config.auth.token.get_secret_value() == "s3cret"
    assert loaded.sources["auth.token"] == source


def test_a_blank_token_is_unset() -> None:  # AUTH-3, CFG-10
    loaded = load_config(sections=[AuthSettings], environ={"AUTH_TOKEN": ""})
    assert loaded.config.auth.token is None


def test_an_empty_token_in_code_is_a_config_error() -> None:  # AUTH-3
    with pytest.raises(ConfigError, match=r"auth\.token"):
        load_config(sections=[AuthSettings], config={"auth": {"token": ""}})


def test_the_token_is_sensitive() -> None:  # AUTH-3, CFG-7, CFG-12
    loaded = _load([[AuthSettings]], None, environ={"AUTH_TOKEN": "s3cret"})
    assert "s3cret" not in loaded.boot_line
    assert "auth.token=***" in loaded.boot_line
    assert loaded.sources["auth.token"] == Source("env", "AUTH_TOKEN")


def test_a_server_extends_the_auth_section_by_subclassing_it() -> None:  # AUTH-3, CFG-3
    @config("auth")
    class LabAuth(AuthSettings):
        realm: str = Field("lab", doc="The realm.", env="AUTH_REALM")

    loaded = load_config(
        sections=[LabAuth], environ={"AUTH_TOKEN": "s3cret", "AUTH_REALM": "ops"}
    )
    assert loaded.config.auth.token.get_secret_value() == "s3cret"
    assert loaded.config.auth.realm == "ops"


def _signed(token: str | None = "s3cret") -> QuickMCP:
    environ = {} if token is None else {"AUTH_TOKEN": token}
    return QuickMCP("t", components=[TokenAuth()], environ=environ)


def test_with_no_token_set_mcp_auth_stays_none() -> None:  # AUTH-5
    assert _signed(None).auth is None


async def test_the_token_gets_in_as_the_admin() -> None:  # AUTH-5, AUTH-6
    mcp = _signed()
    assert mcp.auth is not None
    signed = await mcp.auth.verify_token("s3cret")
    assert signed is not None
    assert signed.principal == Principal("token", "admin")  # type: ignore[attr-defined]
    assert signed.subject == "admin"
    assert signed.claims["sub"] == "admin"
    assert signed.expires_at is None


@pytest.mark.parametrize("bearer", ["s3cre", "s3cret ", "", "s3cret\u2603"])
async def test_anything_else_is_a_plain_miss(bearer: str) -> None:  # AUTH-6
    mcp = _signed()
    assert mcp.auth is not None
    assert await mcp.auth.verify_token(bearer) is None


async def test_neither_the_verifier_nor_its_token_shows_the_secret() -> None:  # AUTH-14
    mcp = _signed()
    assert mcp.auth is not None
    assert "s3cret" not in repr(mcp.auth)
    assert "s3cret" not in repr(await mcp.auth.verify_token("s3cret"))


@pytest.mark.parametrize("environ", [{}, {"AUTH_TOKEN": "s3cret"}])
def test_token_auth_added_twice_is_refused(environ: dict[str, str]) -> None:  # AUTH-2
    class Other(TokenAuth):
        pass

    for components in ([TokenAuth(), TokenAuth()], [TokenAuth(), Other()]):
        with pytest.raises(ValueError, match="TokenAuth"):
            QuickMCP("t", components=components, environ=environ)


def test_a_provider_set_by_something_else_is_refused() -> None:  # AUTH-5
    given = StaticTokenVerifier(tokens={"a": {"client_id": "c", "scopes": []}})
    with pytest.raises(ValueError, match=r"(?s)TokenAuth.*StaticTokenVerifier"):
        QuickMCP(
            "t",
            auth=given,
            components=[TokenAuth()],
            environ={"AUTH_TOKEN": "s3cret"},
        )
    mcp = QuickMCP("t", auth=given, components=[TokenAuth()], environ={})
    assert mcp.auth is given


async def test_a_server_without_token_auth_has_no_auth_section() -> None:  # AUTH-2
    plain = QuickMCP("t", environ={})
    signed = _signed(None)
    assert not hasattr(plain.config, "auth")
    assert hasattr(signed.config, "auth")
    for mcp, expected in ((plain, False), (signed, True)):
        async with asgi_server(mcp.server) as running, running.http_client() as http:
            schema = (await http.get("/config.schema.json")).json()
        assert ("auth" in schema["properties"]) is expected
