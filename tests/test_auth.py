"""The caller a server's sign-in hands to tools and routes."""

from __future__ import annotations

import dataclasses
import logging

import pytest
from fastmcp import Client
from fastmcp.server.auth import StaticTokenVerifier
from fastmcp.utilities.tests import asgi_server
from fastmcp_tasks.client import call_tool_task
from gateway_server import over_http
from starlette.requests import Request
from starlette.responses import JSONResponse

from kubed.mcp import ConfigError, Field, Inject, QuickMCP, Source, config, load_config
from kubed.mcp._config import _load
from kubed.mcp.auth import AuthSettings, Principal, TokenAuth, principal
from kubed.mcp.tasks import TasksComponent

NO_SIGN_IN = (
    "Principal is not registered with this QuickMCP: pass kubed.mcp.auth.TokenAuth() "
    "or OidcAuth() in components="
)
BEARER = {"Authorization": "Bearer s3cret"}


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


def _whoami(mcp: QuickMCP) -> QuickMCP:
    """A tool that returns its caller."""

    @mcp.tool
    def whoami(who: Inject[Principal]) -> dict:
        return {"kind": who.kind, "subject": who.subject, "admin": who.admin}

    return mcp


def _who_routes(mcp: QuickMCP) -> QuickMCP:
    """``/who``, a public route, and ``/custom-who``, a custom route: each answers with
    its caller's subject, or with the LookupError of a server with no sign-in."""

    async def who(request: Request) -> JSONResponse:
        try:
            p = principal()
        except LookupError as error:
            return JSONResponse({"error": str(error)})
        return JSONResponse({"who": None if p is None else p.subject})

    mcp.route("GET", "/who", public=True)(who)
    mcp.custom_route("/custom-who", methods=["GET"])(who)
    return mcp


async def _ask(mcp: QuickMCP, headers: dict[str, str] | None = None) -> list[dict]:
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        return [
            (await http.get(path, headers=headers)).json()
            for path in ("/who", "/custom-who")
        ]


@pytest.mark.parametrize("token", ["s3cret", None])
async def test_a_tool_a_template_and_a_prompt_get_the_anonymous_principal_in_memory(
    token: str | None,
) -> None:  # AUTH-5, AUTH-11
    mcp = _signed(token)

    @mcp.tool
    def tool(who: Inject[Principal]) -> str:
        return who.subject

    @mcp.resource("who://{x}")
    def template(x: str, who: Inject[Principal]) -> str:
        return who.subject

    @mcp.prompt
    def prompt(who: Inject[Principal]) -> str:
        return who.subject

    async with Client(mcp.server) as client:
        assert (await client.call_tool("tool")).data == "anonymous"
        assert (await client.read_resource("who://a"))[0].text == "anonymous"
        got = await client.get_prompt("prompt")
        assert got.messages[0].content.text == "anonymous"


async def test_over_http_the_token_is_the_admin() -> None:  # AUTH-5, AUTH-11
    async with over_http(_whoami(_signed()), headers=BEARER) as client:
        got = (await client.call_tool("whoami")).data
    assert got == {"kind": "token", "subject": "admin", "admin": True}


async def test_over_http_with_nothing_set_the_caller_is_anonymous() -> None:  # AUTH-5
    async with over_http(_whoami(_signed(None))) as client:
        got = (await client.call_tool("whoami")).data
    assert got == {"kind": "anonymous", "subject": "anonymous", "admin": True}


async def test_an_open_route_gets_the_bearers_principal_or_none() -> None:  # AUTH-11
    mcp = _who_routes(_signed())
    assert await _ask(mcp, BEARER) == [{"who": "admin"}] * 2
    assert await _ask(mcp) == [{"who": None}] * 2
    assert await _ask(mcp, {"Authorization": "Bearer wrong"}) == [{"who": None}] * 2


async def test_with_nothing_set_an_open_route_is_anonymous() -> None:  # AUTH-11
    assert await _ask(_who_routes(_signed(None))) == [{"who": "anonymous"}] * 2


async def test_a_server_without_sign_in_has_no_principal() -> None:  # AUTH-11
    mcp = _who_routes(_whoami(QuickMCP("t", environ={})))
    async with Client(mcp.server) as client:
        got = await client.call_tool("whoami", raise_on_error=False)
    assert got.is_error  # as any key with no recipe fails (DI-15)
    assert await _ask(mcp) == [{"error": NO_SIGN_IN}] * 2


async def test_two_servers_keep_their_own_sign_in() -> None:  # AUTH-11
    plain = _who_routes(QuickMCP("t", environ={}))
    signed = _who_routes(_signed())
    assert await _ask(plain, BEARER) == [{"error": NO_SIGN_IN}] * 2
    assert await _ask(signed, BEARER) == [{"who": "admin"}] * 2


def test_principal_outside_any_request_is_a_runtime_error() -> None:  # AUTH-11, DI-15
    with pytest.raises(RuntimeError):
        principal()


async def test_a_server_cannot_override_the_principal() -> None:  # AUTH-11
    mcp = _whoami(_signed())
    mcp.singleton(Principal, lambda: Principal("oidc", "x"))
    async with Client(mcp.server) as client:
        assert (await client.call_tool("whoami")).data["subject"] == "anonymous"


async def test_an_open_route_on_a_server_with_another_provider_has_no_principal() -> (
    None
):  # AUTH-11
    given = StaticTokenVerifier(tokens={"a": {"client_id": "c", "scopes": []}})
    mcp = QuickMCP("t", auth=given, components=[TokenAuth()], environ={})
    assert await _ask(_who_routes(mcp)) == [{"who": None}] * 2


async def _serve(mcp: QuickMCP, http: bool) -> None:
    """Starts and stops ``mcp`` once: over HTTP, or through an in-memory client."""
    async with asgi_server(mcp.server) if http else Client(mcp.server):
        pass


def _named(caplog: pytest.LogCaptureFixture) -> list[tuple[str, int, str]]:
    names = ("kubed.mcp.config", "kubed.mcp.auth")
    return [
        (r.name, r.levelno, r.getMessage()) for r in caplog.records if r.name in names
    ]


@pytest.mark.parametrize(
    ("environ", "http", "line"),
    [
        ({"AUTH_TOKEN": "s3cret"}, True, "auth: token"),
        ({}, True, "auth: none, every caller is admin"),
        ({"AUTH_TOKEN": "s3cret"}, False, "auth: none on stdio"),
        ({}, False, "auth: none on stdio"),
    ],
)
async def test_the_start_line_says_which_sign_in_is_on(
    environ: dict[str, str], http: bool, line: str, caplog
) -> None:  # AUTH-15
    mcp = QuickMCP("t", components=[TokenAuth()], environ=environ)
    with caplog.at_level(logging.INFO):
        await _serve(mcp, http)
    [boot, auth] = _named(caplog)
    assert boot[0] == "kubed.mcp.config"
    assert auth == ("kubed.mcp.auth", logging.INFO, line)


@pytest.mark.parametrize("http", [True, False])
async def test_a_server_without_sign_in_logs_no_auth_line(
    http: bool, caplog
) -> None:  # AUTH-15
    with caplog.at_level(logging.INFO):
        await _serve(QuickMCP("t", environ={}), http)
    assert [r for r in caplog.records if r.name == "kubed.mcp.auth"] == []


def _recording(app, sent: list[list[bytes]]):
    """``app``, keeping every response's headers and body, one list per response."""

    async def recorded(scope, receive, send):
        kept: list[bytes] = []
        sent.append(kept)

        async def keep(message):
            if message["type"] == "http.response.start":
                kept.extend(b"%s: %s" % pair for pair in message.get("headers", []))
            elif message["type"] == "http.response.body":
                kept.append(message.get("body", b""))
            await send(message)

        await app(scope, receive, keep)

    return recorded


async def test_no_secret_in_any_output(caplog) -> None:  # AUTH-14
    caplog.set_level(logging.DEBUG)
    environ = {"AUTH_TOKEN": "s3cret", "LOG_LEVEL": "DEBUG"}
    mcp = QuickMCP("t", components=[TasksComponent(), TokenAuth()], environ=environ)

    @mcp.tool
    def echo(text: str) -> str:
        return text

    @mcp.tool(task=True)
    async def later() -> str:
        return "done"

    @mcp.route("GET", "/thing")
    async def get_thing(request: Request) -> JSONResponse:
        """A thing."""
        return JSONResponse({"ok": True})

    sent: list[list[bytes]] = []
    async with asgi_server(mcp.server) as served:
        running = dataclasses.replace(served, app=_recording(served.app, sent))
        async with Client(running.transport(headers=BEARER)) as client:
            assert (await client.call_tool("echo", {"text": "hi"})).data == "hi"
            task = await call_tool_task(client, "later")
            assert (await task.result()).data == "done"
        async with running.http_client() as http:
            for headers in ({}, {"Authorization": "Bearer wrong-s3cret"}):
                assert (await http.get("/thing", headers=headers)).status_code == 401
            probes = [(await http.get(path)).json() for path in ("/health", "/ready")]
    assert all("auth" not in {**probe, **probe["components"]} for probe in probes)

    plain = QuickMCP(
        "t", components=[TokenAuth()], config={"auth": {"token": "s3cret"}}
    )
    await _serve(plain, False)
    boot = [r.getMessage() for r in caplog.records if r.name == "kubed.mcp.config"]
    assert len(boot) == 2
    assert "auth.token=***" in boot[1]

    outputs = [
        *(b"".join(response).decode("utf-8", "replace") for response in sent),
        *(str(vars(record)) for record in caplog.records),
        caplog.text,
        repr(mcp.auth),
        repr(mcp.config),
        repr(plain.config),
    ]
    assert [output for output in outputs if "s3cret" in output] == []
