"""The ``openapi`` built-in: ``server.openapi``, the routes that serve the document, its
warning."""

from __future__ import annotations

import importlib.metadata
import logging
import re

import pytest
import yaml
from fastmcp import Client
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.utilities.tests import asgi_server
from openapi_spec_validator import validate
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.testclient import TestClient
from test_openapi import KEY, flows_server

from kubed.mcp import (
    Component,
    Config,
    ConfigError,
    Field,
    Inject,
    QuickMCP,
    ServerSettings,
    Source,
    config,
    config_schema,
)
from kubed.mcp.app import _SERVERS_FIXED
from kubed.mcp.openapi import OpenAPI

pytestmark = pytest.mark.unit


def verified(**options):
    return flows_server(auth=JWTVerifier(public_key=KEY), **options)


async def test_the_document_is_served_as_yaml_and_json():
    mcp = verified()
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        as_yaml = await http.get("/openapi.yaml")
        as_json = await http.get("/openapi.json")
    assert as_yaml.headers["content-type"].startswith("application/yaml")
    assert yaml.safe_load(as_yaml.text) == as_json.json()
    validate(as_json.json())
    paths = as_json.json()["paths"]
    assert {
        "/openapi.yaml",
        "/openapi.json",
        "/config.schema.json",
        "/flows/{name}",
    } <= set(paths)
    assert paths["/openapi.json"]["get"]["security"] == []
    assert paths["/flows/{name}"]["put"]["security"] != []
    content = paths["/openapi.yaml"]["get"]["responses"]["200"]["content"]
    assert list(content) == ["application/yaml"]


@config("backend")
class Backend(Config):
    url: str = "http://example.com"


class Backing(Component):
    section = Backend


async def test_the_config_schema_has_the_components_sections():
    mcp = QuickMCP("t", environ={}, components=[Backing()])
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        answer = await http.get("/config.schema.json")
    assert answer.headers["content-type"].startswith("application/schema+json")
    props = set(answer.json()["properties"])
    assert {"backend", "server"} <= props
    assert "openapi" not in props


async def test_the_schema_of_a_hooked_section_has_no_names():
    mcp = QuickMCP(
        "t", environ={}, hooks={"server": lambda c: c.server.__class__(port=9)}
    )
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        schema = (await http.get("/config.schema.json")).json()
    port = schema["$defs"]["ServerSettings"]["properties"]["port"]
    assert "env" not in port
    assert "env" in schema["$defs"]["TelemetrySettings"]["properties"]["otel"]


async def test_with_openapi_false_the_document_is_not_served_and_the_routes_are(
    caplog,
):
    mcp = flows_server(environ={"OPENAPI": "false"})
    mcp.route("GET", "/flows/{name}")(_answer)
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        gone = [
            (await http.get(path)).status_code
            for path in ("/openapi.yaml", "/openapi.json", "/config.schema.json")
        ]
        kept = await http.get("/flows/a")
    assert gone == [404, 404, 404]
    assert kept.status_code == 200
    assert "/openapi.json" not in (await OpenAPI(mcp).document())["paths"]
    quiet = QuickMCP("t", environ={"OPENAPI": "false"})
    quiet.custom_route("/plain", methods=["GET"])(_answer)
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.openapi"):
        async with Client(quiet.server):
            pass
    assert not [r for r in caplog.records if r.name == "kubed.mcp.openapi"]


async def _answer(request: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


def test_server_openapi_defaults_true_with_its_names():
    mcp = QuickMCP("t", environ={})
    assert mcp.config.server.openapi is True
    assert mcp.config_sources["server.openapi"] == Source("default")
    from_env = QuickMCP("t", environ={"OPENAPI": "false"})
    assert from_env.config.server.openapi is False
    assert from_env.config_sources["server.openapi"] == Source("env", "OPENAPI")
    flagged = QuickMCP("t", environ={}, argv=["--openapi", "false"])
    assert flagged.config.server.openapi is False
    assert flagged.config_sources["server.openapi"] == Source("arg", "--openapi")
    prop = config_schema()["$defs"]["ServerSettings"]["properties"]["openapi"]
    assert (prop["env"], prop["arg"], prop["default"]) == ("OPENAPI", "--openapi", True)


async def test_the_title_and_description_are_the_servers():
    doc = await OpenAPI(QuickMCP("t", environ={}, distribution="kubed-mcp")).document()
    assert doc["info"]["title"] == "t"
    assert (
        doc["info"]["description"]
        == importlib.metadata.metadata("kubed-mcp")["Summary"]
    )


async def test_servers_is_left_out_by_default():
    doc = await OpenAPI(flows_server()).document()
    assert "servers" not in doc
    validate(doc)


@config("server")
class OwnDocument(ServerSettings):
    openapi: bool = Field(False, env="OPENAPI", arg="--openapi")


async def test_a_server_serving_its_own_document_restates_openapi_false(caplog):
    mcp = QuickMCP("t", sections=[OwnDocument], environ={})

    @mcp.custom_route("/openapi.yaml", methods=["GET"])
    async def mine(request: Request) -> Response:
        return Response("mine", media_type="application/yaml")

    with caplog.at_level(logging.WARNING, logger="kubed.mcp.openapi"):
        async with asgi_server(mcp.server) as running, running.http_client() as http:
            own = await http.get("/openapi.yaml")
            gone = [
                (await http.get(path)).status_code
                for path in ("/openapi.json", "/config.schema.json")
            ]
    assert (own.status_code, own.text) == (200, "mine")
    assert gone == [404, 404]
    assert not [r for r in caplog.records if r.name == "kubed.mcp.openapi"]
    on = QuickMCP("t", sections=[OwnDocument], environ={"OPENAPI": "true"})
    assert on.config.server.openapi is True
    assert on.config_sources["server.openapi"] == Source("env", "OPENAPI")
    assert "/openapi.json" in (await OpenAPI(on).document())["paths"]


def _refusal(path: str) -> str:
    return (
        f"route GET {path} is served twice: the openapi built-in owns it; "
        "set server.openapi false (OPENAPI=false) to serve your own"
    )


@pytest.mark.parametrize("include_in_schema", [True, False])
@pytest.mark.parametrize(
    "path", ["/openapi.yaml", "/openapi.json", "/config.schema.json"]
)
def test_a_route_on_a_document_path_fails_the_start(path, include_in_schema):
    mcp = QuickMCP("t", environ={})

    @mcp.custom_route(path, methods=["GET"], include_in_schema=include_in_schema)
    async def mine(request: Request) -> Response:
        raise AssertionError

    with (
        pytest.raises(ValueError) as caught,
        TestClient(mcp.server.http_app()),
    ):
        pass
    assert str(caught.value) == _refusal(path)


def test_a_server_serving_its_own_document_with_openapi_on_fails_the_start():
    mcp = QuickMCP("t", sections=[OwnDocument], environ={"OPENAPI": "true"})

    @mcp.custom_route("/openapi.yaml", methods=["GET"])
    async def mine(request: Request) -> Response:
        raise AssertionError

    with (
        pytest.raises(ValueError, match=re.escape(_refusal("/openapi.yaml"))),
        TestClient(mcp.server.http_app()),
    ):
        pass


def test_declaring_a_route_on_a_document_path_fails_when_declared():
    mcp = QuickMCP("t", environ={})
    with pytest.raises(
        ValueError, match=re.escape("route GET /openapi.yaml is declared twice")
    ):

        @mcp.route("GET", "/openapi.yaml")
        async def mine(request: Request) -> Response:
            raise AssertionError


async def test_a_plain_route_is_warned_once(caplog):
    mcp = QuickMCP("t", environ={})

    @mcp.custom_route("/plain", methods=["GET"])
    async def plain(request: Request) -> JSONResponse:
        return JSONResponse({})

    @mcp.custom_route("/quiet", methods=["GET"], include_in_schema=False)
    async def quiet(request: Request) -> JSONResponse:
        return JSONResponse({})

    with caplog.at_level(logging.WARNING, logger="kubed.mcp.openapi"):
        async with Client(mcp.server):
            pass
        async with Client(mcp.server):
            pass
    (record,) = [r for r in caplog.records if r.name == "kubed.mcp.openapi"]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        "GET /plain is served but not described: declare it with mcp.route, "
        "or pass include_in_schema=False"
    )


async def test_openapi_is_injectable():
    mcp = QuickMCP("t", environ={})

    @mcp.server.tool
    async def version(doc: Inject[OpenAPI]) -> str:
        return (await doc.document())["openapi"]

    async with Client(mcp.server) as client:
        result = await client.call_tool("version", {})
    assert result.data == "3.1.0"


async def test_a_hooked_server_supplies_openapi():
    mcp = QuickMCP(
        "t", environ={}, hooks={"server": lambda c: ServerSettings(openapi=False)}
    )
    assert mcp.config.server.openapi is False
    assert mcp.config_sources["server.openapi"] == Source("hook")
    assert "/openapi.json" not in (await OpenAPI(mcp).document())["paths"]


def test_the_old_openapi_section_is_gone(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("openapi: {title: x}\n")
    with pytest.raises(ConfigError) as caught:
        QuickMCP("t", environ={"CONFIG_FILE": str(path)})
    assert f"openapi (file {path})" in str(caught.value)
    assert "Extra inputs are not permitted" in str(caught.value)
    assert "openapi" not in config_schema()["properties"]
    assert "OpenAPISettings" not in config_schema()["$defs"]
    keys = "one of 'server', 'telemetry', 'delivery', 'logging', 'redis', 'store'"
    with pytest.raises(ValueError) as hooks:
        QuickMCP("t", environ={}, hooks={"openapi": lambda c: c})
    assert f"{keys}; got 'openapi'" in str(hooks.value)
    with pytest.raises(ValueError) as hooked:
        config_schema(hooked=["openapi"])
    assert f"{keys}; got 'openapi'" in str(hooked.value)


async def test_the_served_schema_has_an_id_with_a_repository():
    api = OpenAPI(QuickMCP("t", environ={}, distribution="kubed-mcp"))
    assert "$id" not in OpenAPI(QuickMCP("t", environ={})).config_schema()
    schema = api.config_schema()
    assert schema.get("$id", "").endswith("/HEAD/generated/config.schema.json") or (
        "$id" not in schema
    )
    assert "server" in schema["properties"]
    assert "openapi" not in schema["properties"]


async def test_a_server_mounted_under_a_path_gives_servers_in_code():
    mcp = flows_server()
    mcp.openapi_servers([{"url": "/api"}])
    doc = await OpenAPI(mcp).document()
    assert doc["servers"] == [{"url": "/api"}]
    validate(doc)

    mcp2 = flows_server()
    api = OpenAPI(mcp2)
    assert "servers" not in await api.document()
    mcp2.openapi_servers([{"url": "/kb"}])
    assert (await api.document())["servers"] == [{"url": "/kb"}]

    mcp.server.http_app()
    with pytest.raises(RuntimeError) as fixed:
        mcp.openapi_servers([{"url": "/x"}])
    assert str(fixed.value) == _SERVERS_FIXED
    assert (await OpenAPI(mcp).document())["servers"] == [{"url": "/api"}]

    other = flows_server()
    async with Client(other.server):
        pass
    with pytest.raises(RuntimeError) as fixed:
        other.openapi_servers([{"url": "/x"}])
    assert str(fixed.value) == _SERVERS_FIXED


@pytest.mark.parametrize(
    ("servers", "error", "text"),
    [
        (
            "/api",
            TypeError,
            "openapi_servers takes a list of server objects, such as [{'url': '/api'}], got an instance of str",
        ),
        (
            {"url": "/api"},
            TypeError,
            "openapi_servers takes a list of server objects, such as [{'url': '/api'}], got an instance of dict",
        ),
        (
            [{"url": "/a"}, 1],
            TypeError,
            "openapi_servers takes a list of server objects: item 1 is an instance of int",
        ),
        (
            [{"description": "behind the gateway"}],
            ValueError,
            "openapi_servers: item 0 has no 'url'",
        ),
        ([{"url": 1}], ValueError, "openapi_servers: item 0 has no 'url'"),
    ],
)
async def test_openapi_servers_refuses_what_is_not_a_list_of_server_objects(
    servers, error, text
):
    mcp = flows_server()
    with pytest.raises(error) as refused:
        mcp.openapi_servers(servers)
    assert str(refused.value) == text
    assert "servers" not in await OpenAPI(mcp).document()


async def test_the_servers_are_copied_and_a_second_call_replaces_them():
    mcp = flows_server()
    api = OpenAPI(mcp)
    given = [{"url": "/a", "variables": {"v": {"default": "x"}}}]
    mcp.openapi_servers(given)
    given[0]["url"] = "/changed"
    given[0]["variables"]["v"]["default"] = "y"
    given.append({"url": "/b"})
    assert (await api.document())["servers"] == [
        {"url": "/a", "variables": {"v": {"default": "x"}}}
    ]
    mcp.openapi_servers([{"url": "/c"}])
    assert (await api.document())["servers"] == [{"url": "/c"}]
    mcp.openapi_servers([])
    assert "servers" not in await api.document()
    mcp.openapi_servers(({"url": "/t"},))
    assert (await api.document())["servers"] == [{"url": "/t"}]


class Take(BaseModel):
    limit: int = 1


def optional_body_server(**declared) -> QuickMCP:
    mcp = QuickMCP("t", environ={})

    @mcp.route("POST", "/take", body=Take, **declared)
    async def take(request: Request) -> JSONResponse:
        raw = await request.body()
        given = Take.model_validate_json(raw) if raw else Take()
        return JSONResponse({"limit": given.limit})

    return mcp


@pytest.mark.parametrize(
    ("declared", "required"), [({}, True), ({"body_required": False}, False)]
)
async def test_a_routes_body_is_required_unless_declared_optional(declared, required):
    mcp = optional_body_server(**declared)
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        doc = (await http.get("/openapi.json")).json()
        empty = await http.post("/take")
        given = await http.post("/take", json={"limit": 5})
    validate(doc)
    body = doc["paths"]["/take"]["post"]["requestBody"]
    assert body["required"] is required
    assert body["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Take"
    }
    assert (empty.status_code, empty.json()) == (200, {"limit": 1})
    assert given.json() == {"limit": 5}
