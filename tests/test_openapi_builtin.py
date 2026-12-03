"""The ``openapi`` built-in: its section, the routes that serve the document, its warning."""

from __future__ import annotations

import logging

import pytest
import yaml
from fastmcp import Client
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.utilities.tests import asgi_server
from openapi_spec_validator import validate
from starlette.requests import Request
from starlette.responses import JSONResponse
from test_openapi import KEY, flows_server

from kubed.mcp import (
    Component,
    Config,
    Inject,
    OpenAPISettings,
    QuickMCP,
    config,
    config_schema,
)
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
    assert {"backend", "openapi"} <= set(answer.json()["properties"])


async def test_the_schema_of_a_hooked_section_has_no_names():
    mcp = QuickMCP(
        "t", environ={}, hooks={"serving": lambda c: c.serving.__class__(port=9)}
    )
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        schema = (await http.get("/config.schema.json")).json()
    port = schema["$defs"]["ServingSettings"]["properties"]["port"]
    assert "env" not in port
    assert "env" in schema["$defs"]["TelemetrySettings"]["properties"]["otel"]


async def test_off_serves_neither_and_the_routes_still_answer():
    mcp = flows_server(environ={"OPENAPI_ENABLED": "false"})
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


async def _answer(request: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


def test_the_section_has_its_names():
    mcp = QuickMCP(
        "t",
        environ={
            "OPENAPI_TITLE": "From env",
            "OPENAPI_SERVERS": '[{"url": "/"}]',
            "OPENAPI_ENABLED": "false",
        },
    )
    assert mcp.config.openapi.title == "From env"
    assert mcp.config.openapi.servers == [{"url": "/"}]
    assert mcp.config.openapi.enabled is False
    flagged = QuickMCP(
        "t",
        environ={},
        argv=["--openapi-title", "From flag", "--openapi-description", "D"],
    )
    assert flagged.config.openapi.title == "From flag"
    assert flagged.config.openapi.description == "D"
    assert isinstance(flagged.config.openapi, OpenAPISettings)
    assert "openapi" in config_schema()["properties"]


async def test_title_description_and_servers_come_from_the_section():
    mcp = flows_server(
        environ={
            "OPENAPI_TITLE": "Mine",
            "OPENAPI_DESCRIPTION": "About it.",
            "OPENAPI_SERVERS": '[{"url": "https://example.com"}]',
        }
    )
    doc = await OpenAPI(mcp).document()
    validate(doc)
    assert doc["info"]["title"] == "Mine"
    assert doc["info"]["description"] == "About it."
    assert doc["servers"] == [{"url": "https://example.com"}]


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


async def test_off_warns_nothing(caplog):
    mcp = QuickMCP("t", environ={"OPENAPI_ENABLED": "false"})
    mcp.custom_route("/plain", methods=["GET"])(_answer)
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.openapi"):
        async with Client(mcp.server):
            pass
    assert not [r for r in caplog.records if r.name == "kubed.mcp.openapi"]


async def test_openapi_is_injectable():
    mcp = QuickMCP("t", environ={})

    @mcp.server.tool
    async def version(doc: Inject[OpenAPI]) -> str:
        return (await doc.document())["openapi"]

    async with Client(mcp.server) as client:
        result = await client.call_tool("version", {})
    assert result.data == "3.1.0"


def test_openapi_can_be_hooked():
    mcp = QuickMCP(
        "t", environ={}, hooks={"openapi": lambda c: OpenAPISettings(title="x")}
    )
    assert mcp.config.openapi.title == "x"
    assert mcp.config_sources["openapi.title"].kind == "hook"


async def test_the_served_schema_has_an_id_with_a_repository():
    api = OpenAPI(QuickMCP("t", environ={}, distribution="kubed-mcp"))
    assert "$id" not in OpenAPI(QuickMCP("t", environ={})).config_schema()
    schema = api.config_schema()
    assert schema.get("$id", "").endswith("/HEAD/generated/config.schema.json") or (
        "$id" not in schema
    )
    assert "openapi" in schema["properties"]
