"""The OpenAPI document: built from a server's routes and models, by pydantic."""

from __future__ import annotations

from importlib.metadata import version
from typing import Any
from unittest.mock import patch

import pytest
from fastmcp.server.auth import MultiAuth
from fastmcp.server.auth.oidc_proxy import OIDCConfiguration, OIDCProxy
from fastmcp.server.auth.providers.jwt import (
    JWTVerifier,
    RSAKeyPair,
    StaticTokenVerifier,
)
from gateway_server import over_http
from openapi_spec_validator import validate
from pydantic import BaseModel, computed_field
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

from kubed.mcp import QuickMCP
from kubed.mcp._oidc import OidcVerifier
from kubed.mcp.auth import OidcSettings
from kubed.mcp.openapi import OpenAPI, tool

pytestmark = pytest.mark.unit

REF = "#/components/schemas/"


class Flow(BaseModel):
    steps: list[str] = []


class Saved(BaseModel):
    name: str


class Sel(BaseModel):
    css: str


class Item(BaseModel):
    id: int


async def handler(request: Request) -> JSONResponse:
    return JSONResponse({})


def flows_server(**options: Any) -> QuickMCP:
    options.setdefault("environ", {})
    mcp = QuickMCP("t", version="1.2.3", **options)

    @mcp.route(
        "PUT", "/flows/{name}", body=Flow, response=Saved, errors={404: "No such flow."}
    )
    async def save_flow(request: Request) -> JSONResponse:
        """Save a flow.

        Replaces one of the same name."""
        return JSONResponse({})

    return mcp


async def built(mcp: QuickMCP) -> dict[str, Any]:
    doc = await OpenAPI(mcp).document()
    validate(doc)
    return doc


def refs(node: Any) -> set[str]:
    if isinstance(node, dict):
        found = {node["$ref"]} if isinstance(node.get("$ref"), str) else set()
        return found.union(*(refs(v) for v in node.values()))
    if isinstance(node, list):
        return set().union(*(refs(v) for v in node))
    return set()


async def test_a_route_is_described_from_its_models():
    doc = await built(flows_server())
    op = doc["paths"]["/flows/{name}"]["put"]
    assert doc["openapi"] == "3.1.0" and doc["info"]["version"] == "1.2.3"
    assert (op["operationId"], op["summary"], op["description"]) == (
        "save_flow",
        "Save a flow.",
        "Replaces one of the same name.",
    )
    body = op["requestBody"]
    assert body["required"] is True
    assert body["content"]["application/json"]["schema"] == {"$ref": REF + "Flow"}
    ok = op["responses"]["200"]
    assert ok["description"] == "Save a flow."
    assert ok["content"]["application/json"]["schema"] == {"$ref": REF + "Saved"}
    missing = op["responses"]["404"]
    assert missing["description"] == "No such flow."
    assert missing["content"]["application/json"]["schema"] == {"$ref": REF + "Error"}
    assert set(doc["components"]["schemas"]["Error"]["properties"]) == {
        "error",
        "detail",
    }


async def test_path_parameters_are_declared():
    mcp = QuickMCP("t", environ={})
    mcp.route("GET", "/flows/{name}")(handler)

    async def item(request: Request) -> JSONResponse:
        return JSONResponse({})

    mcp.route("GET", "/items/{id:int}")(item)

    async def ratio(request: Request) -> JSONResponse:
        return JSONResponse({})

    mcp.route("GET", "/r/{x:float}/{u:uuid}/{rest:path}")(ratio)
    doc = await built(mcp)
    flows = doc["paths"]["/flows/{name}"]["get"]["parameters"]
    assert flows == [
        {"name": "name", "in": "path", "required": True, "schema": {"type": "string"}}
    ]
    assert "/items/{id}" in doc["paths"]
    assert doc["paths"]["/items/{id}"]["get"]["parameters"] == [
        {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}
    ]
    by_name = {
        p["name"]: p["schema"]
        for p in doc["paths"]["/r/{x}/{u}/{rest}"]["get"]["parameters"]
    }
    assert by_name == {
        "x": {"type": "number"},
        "u": {"type": "string", "format": "uuid"},
        "rest": {"type": "string"},
    }


async def test_query_and_header_parameters_and_a_media_type_are_described():
    from kubed.mcp.openapi import Param

    mcp = QuickMCP("t", environ={})
    mcp.route(
        "POST",
        "/up/{name}",
        body={"type": "string", "format": "binary"},
        media_type="application/octet-stream",
        parameters=[
            Param("page", schema=int, description="Which page."),
            Param("X-Id", "header", required=True),
            Param("item", schema=Item),
        ],
    )(handler)
    doc = await built(mcp)
    op = doc["paths"]["/up/{name}"]["post"]
    assert op["requestBody"]["content"] == {
        "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
    }
    params = {(p["in"], p["name"]): p for p in op["parameters"]}
    assert params[("query", "page")] == {
        "name": "page",
        "in": "query",
        "required": False,
        "description": "Which page.",
        "schema": {"type": "integer"},
    }
    assert params[("header", "X-Id")]["required"] is True
    assert params[("query", "item")]["schema"] == {"$ref": REF + "Item"}
    assert "Item" in doc["components"]["schemas"]


async def test_a_model_whose_modes_differ_is_input_and_output():
    class Both(BaseModel):
        a: int

        @computed_field
        def b(self) -> int:
            return 1

    mcp = QuickMCP("t", environ={})
    mcp.route("POST", "/both", body=Both, response=Both)(handler)
    doc = await built(mcp)
    schemas = doc["components"]["schemas"]
    assert {"Both-Input", "Both-Output"} <= set(schemas)
    op = doc["paths"]["/both"]["post"]
    assert op["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": REF + "Both-Input"
    }
    assert op["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": REF + "Both-Output"
    }


async def test_a_list_of_models_is_an_array_of_refs():
    mcp = QuickMCP("t", environ={})
    mcp.route("GET", "/items", response=list[Item])(handler)
    doc = await built(mcp)
    schema = doc["paths"]["/items"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert schema == {"type": "array", "items": {"$ref": REF + "Item"}}
    assert "Item" in doc["components"]["schemas"]


def clicking() -> QuickMCP:
    mcp = QuickMCP("t", environ={})

    @mcp.tool
    def click(selector: Sel, n: int = 1) -> str:
        return "ok"

    return mcp


async def test_a_tools_arguments_are_a_body_and_its_defs_are_components():
    mcp = clicking()
    mcp.route("POST", "/click", body=tool("click"))(handler)
    doc = await built(mcp)
    body = doc["paths"]["/click"]["post"]["requestBody"]["content"]["application/json"][
        "schema"
    ]
    assert set(body["properties"]) == {"selector", "n"}
    assert body["properties"]["selector"] == {"$ref": REF + "Sel"}
    assert "Sel" in doc["components"]["schemas"]
    assert "$defs" not in str(doc)


async def test_a_model_a_tool_and_a_route_share_is_described_once():
    mcp = clicking()
    mcp.route("POST", "/click", body=tool("click"), response=Sel)(handler)
    doc = await built(mcp)
    sel = doc["components"]["schemas"]["Sel"]
    # pydantic's, with its titles
    assert sel["title"] == "Sel"
    assert [n for n in doc["components"]["schemas"] if n.startswith("Sel")] == ["Sel"]


async def test_two_different_schemas_under_one_name_fail_the_build():
    mcp = QuickMCP("t", environ={})
    mcp.route(
        "POST",
        "/x",
        body={
            "$defs": {"Sel": {"type": "string"}},
            "$ref": "#/$defs/Sel",
        },
        response=Sel,
    )(handler)
    with pytest.raises(ValueError, match=r"^schema Sel is defined twice$"):
        await OpenAPI(mcp).document()


async def test_a_ref_to_nothing_fails_the_build():
    mcp = QuickMCP("t", environ={})
    mcp.route("POST", "/x", body={"$ref": REF + "Nope"})(handler)
    with pytest.raises(
        ValueError, match=r"^schema Nope is referenced but not defined$"
    ):
        await OpenAPI(mcp).document()


async def test_a_schema_model_is_described_without_a_route():
    mcp = QuickMCP("t", environ={})

    @mcp.schema
    class Extra(BaseModel):
        a: int

    mcp.route("POST", "/x", body={"$ref": REF + "Extra"})(handler)
    doc = await built(mcp)
    assert "Extra" in doc["components"]["schemas"]


async def test_a_route_naming_an_unknown_tool_fails_the_build():
    for fields in (
        {"body": tool("nope")},
        {"response": tool("nope")},
        {"mcp_tool": "nope"},
    ):
        mcp = QuickMCP("t", environ={})
        mcp.route("GET", "/x", **fields)(handler)
        with pytest.raises(
            ValueError,
            match=r"^route GET /x names tool 'nope', which is not registered$",
        ):
            await OpenAPI(mcp).document()


async def test_paths_are_sorted_and_head_is_not_described():
    mcp = QuickMCP("t", environ={"OPENAPI": "false"})
    mcp.route("GET", "/b")(handler)
    mcp.route("GET", "/a")(_third)
    doc = await built(mcp)
    assert [p for p in doc["paths"] if p not in ("/health", "/ready", "/started")] == [
        "/a",
        "/b",
    ]
    assert list(doc["paths"]["/a"]) == ["get"]


async def test_methods_of_one_path_share_an_item_in_order():
    mcp = QuickMCP("t", environ={})

    async def made(request: Request) -> JSONResponse:
        return JSONResponse({})

    mcp.route("DELETE", "/x")(handler)
    mcp.route("POST", "/x")(made)
    mcp.route("GET", "/x")(_third)
    doc = await built(mcp)
    assert list(doc["paths"]["/x"]) == ["get", "post", "delete"]


async def _third(request: Request) -> JSONResponse:
    return JSONResponse({})


async def test_responses_and_errors_are_listed():
    mcp = QuickMCP("t", environ={})
    mcp.route(
        "POST",
        "/x",
        responses={201: ("Created.", Saved), 204: ("Gone.", None)},
        errors={409: "Taken.", 400: "Bad."},
    )(handler)
    doc = await built(mcp)
    responses = doc["paths"]["/x"]["post"]["responses"]
    assert list(responses) == ["201", "204", "400", "409"]
    assert responses["201"]["description"] == "Created."
    assert responses["201"]["content"]["application/json"]["schema"] == {
        "$ref": REF + "Saved"
    }
    assert responses["204"] == {"description": "Gone."}
    assert responses["409"]["content"]["application/json"]["schema"] == {
        "$ref": REF + "Error"
    }


async def test_a_route_with_nothing_declared_answers_ok():
    mcp = QuickMCP("t", environ={})
    mcp.route("GET", "/x")(handler)
    doc = await built(mcp)
    assert doc["paths"]["/x"]["get"]["responses"] == {"200": {"description": "OK"}}


async def test_several_methods_get_one_operation_id_each():
    mcp = QuickMCP("t", environ={})

    async def f(request: Request) -> JSONResponse:
        return JSONResponse({})

    mcp.route(["GET", "POST"], "/f")(f)
    doc = await built(mcp)
    assert doc["paths"]["/f"]["get"]["operationId"] == "f_get"
    assert doc["paths"]["/f"]["post"]["operationId"] == "f_post"


async def test_an_operation_id_used_twice_fails_the_build():
    mcp = QuickMCP("t", environ={})

    async def f(request: Request) -> JSONResponse:
        return JSONResponse({})

    async def g(request: Request) -> JSONResponse:
        return JSONResponse({})

    g.__name__ = "f"
    mcp.route("GET", "/a")(f)
    mcp.route("POST", "/b")(g)
    with pytest.raises(
        ValueError, match=r"operationId f is used twice.*GET /a.*POST /b"
    ):
        await OpenAPI(mcp).document()


async def test_twin_names_are_written():
    mcp = QuickMCP("t", environ={})

    @mcp.tool
    def save_flow() -> str:
        return "ok"

    mcp.route("GET", "/x", mcp_tool="save_flow", mcp_resource="flow://x", tags=["a"])(
        handler
    )
    mcp.route("GET", "/y")(_third)
    doc = await built(mcp)
    op = doc["paths"]["/x"]["get"]
    assert (op["x-mcp-tool"], op["x-mcp-resource"], op["tags"]) == (
        "save_flow",
        "flow://x",
        ["a"],
    )
    assert not {"x-mcp-tool", "x-mcp-resource", "tags"} & set(doc["paths"]["/y"]["get"])


async def test_a_route_left_out_of_the_schema_is_not_described():
    mcp = QuickMCP("t", environ={"OPENAPI": "false"})
    mcp.route("GET", "/x", include_in_schema=False)(handler)
    assert "/x" not in (await built(mcp))["paths"]


async def test_info_comes_from_the_distribution():
    doc = await built(QuickMCP("t", environ={}, distribution="kubed-mcp"))
    assert doc["info"]["description"].startswith("Build FastMCP servers")
    assert doc["info"]["license"] == {"name": "MIT", "identifier": "MIT"}
    assert doc["info"]["title"] == "t"
    bare = await built(QuickMCP("t", environ={}))
    assert "description" not in bare["info"] and "license" not in bare["info"]
    assert bare["info"]["version"] == "0.0.0"
    assert "servers" not in bare


async def test_the_version_falls_back_to_the_distribution():
    doc = await built(QuickMCP("t", environ={}, distribution="kubed-mcp"))
    assert doc["info"]["version"] == version("kubed-mcp")


KEY = RSAKeyPair.generate().public_key
STATIC = StaticTokenVerifier(tokens={"t": {"client_id": "c", "scopes": []}})
OIDC = OidcVerifier(
    OidcSettings(
        issuer="https://id.example.com/realms/x/",
        audience="https://mcp.example.com",
        jwks_uri="https://id.example.com/realms/x/certs",
    )
)


@pytest.mark.parametrize(
    ("auth", "schemes"),
    [
        (None, []),
        (STATIC, ["bearer"]),
        (
            MultiAuth(verifiers=[STATIC, JWTVerifier(public_key=KEY)]),
            ["bearer"],
        ),
        (OIDC, ["oidc"]),
        (MultiAuth(verifiers={"token": STATIC, "oidc": OIDC}), ["bearer", "oidc"]),
    ],
)
async def test_security_is_derived_from_the_auth(auth, schemes):  # OAS-9
    mcp = QuickMCP("t", environ={})
    mcp.auth = auth
    mcp.route("GET", "/closed")(handler)
    mcp.route("GET", "/open", public=True)(_third)
    doc = await built(mcp)
    assert list(doc["components"].get("securitySchemes", {})) == schemes
    closed = doc["paths"]["/closed"]["get"]
    opened = doc["paths"]["/open"]["get"]
    if schemes:
        assert closed["security"] == [{s: []} for s in schemes]
        assert opened["security"] == []
        assert "security" not in doc
    else:
        assert "security" not in closed and "security" not in opened
        assert doc["security"] == []
    found = doc["components"].get("securitySchemes", {})
    if "bearer" in schemes:
        assert found["bearer"] == {"type": "http", "scheme": "bearer"}
    if "oidc" in schemes:  # one slash, whether or not the issuer ends in one
        assert found["oidc"] == {
            "type": "openIdConnect",
            "openIdConnectUrl": "https://id.example.com/realms/x/.well-known/openid-configuration",
        }


async def test_an_oidc_proxy_is_open_id_connect():
    config = OIDCConfiguration(
        strict=False,
        issuer="https://id.example.com",
        authorization_endpoint="https://id.example.com/auth",
        token_endpoint="https://id.example.com/token",
        jwks_uri="https://id.example.com/jwks",
    )
    with patch.object(OIDCProxy, "get_oidc_configuration", return_value=config):
        auth = OIDCProxy(
            config_url="https://id.example.com/.well-known/openid-configuration",
            client_id="c",
            client_secret="s",
            base_url="https://app.example.com",
            jwt_signing_key="k" * 32,
        )
    mcp = QuickMCP("t", environ={})
    mcp.auth = auth
    mcp.route("GET", "/x")(handler)
    doc = await built(mcp)
    assert doc["components"]["securitySchemes"] == {
        "oidc": {
            "type": "openIdConnect",
            "openIdConnectUrl": "https://id.example.com/.well-known/openid-configuration",
        }
    }
    assert doc["paths"]["/x"]["get"]["security"] == [{"oidc": []}]


async def test_the_document_is_kept_until_the_routes_change(monkeypatch):
    mcp = flows_server()
    api = OpenAPI(mcp)
    builds = []
    build = api._build

    async def counted():
        builds.append(1)
        return await build()

    monkeypatch.setattr(api, "_build", counted)
    first = await api.document()
    assert await api.document() == first and len(builds) == 1
    mcp.route("GET", "/later")(handler)
    second = await api.document()
    assert len(builds) == 2 and "/later" in second["paths"]


async def test_the_written_document_says_0_0_0():
    api = OpenAPI(flows_server())
    written = await api.written()
    assert written["info"]["version"] == "0.0.0"
    assert (await api.document())["info"]["version"] == "1.2.3"
    validate(written)


async def test_every_ref_resolves_in_a_busy_document():
    mcp = clicking()
    mcp.route("POST", "/click", body=tool("click"), response=list[Sel])(handler)
    doc = await built(mcp)
    names = set(doc["components"]["schemas"])
    assert {r.removeprefix(REF) for r in refs(doc) if r.startswith(REF)} <= names


async def test_the_written_forms():
    import json

    import yaml

    from kubed.mcp.openapi import _json, _yaml

    doc = await built(flows_server())
    assert yaml.safe_load(_yaml(doc)) == doc
    text = _json(doc)
    assert text.endswith("}\n") and json.loads(text) == doc
    assert list(yaml.safe_load(_yaml(doc))) == list(doc)


async def test_a_version_equal_to_fastmcps_own_is_the_servers():
    import fastmcp

    mcp = QuickMCP("t", environ={}, version=fastmcp.__version__)
    assert (await built(mcp))["info"]["version"] == fastmcp.__version__
    unversioned = QuickMCP("t", environ={}, distribution="kubed-mcp")
    assert (await built(unversioned))["info"]["version"] != fastmcp.__version__
    unset = QuickMCP("t", environ={}, version=None, distribution="kubed-mcp")
    assert (await built(unset))["info"]["version"] == (await built(unversioned))[
        "info"
    ]["version"]


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"version": "1.2.3"}, "1.2.3"),
        ({"distribution": "kubed-mcp"}, version("kubed-mcp")),
        ({"distribution": "no-such-distribution"}, "0.0.0"),
        ({}, "0.0.0"),
    ],
)
async def test_initialize_health_and_the_document_name_one_version(options, expected):
    mcp = QuickMCP("t", environ={}, **options)
    async with over_http(mcp, mode="legacy") as client:
        assert client.initialize_result.server_info.version == expected
    with TestClient(mcp.server.http_app()) as client:
        assert client.get("/health").json()["version"] == expected
    assert (await built(mcp))["info"]["version"] == expected


async def test_a_callers_change_to_the_document_is_not_served():
    openapi = OpenAPI(QuickMCP("t", environ={}))
    (await openapi.document())["info"]["title"] = "changed"
    assert (await openapi.document())["info"]["title"] != "changed"
