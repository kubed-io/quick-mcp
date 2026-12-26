"""The routes a server declares, recorded for its OpenAPI document."""

from __future__ import annotations

import copy
import functools
import inspect
import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar

import yaml
from pydantic import BaseModel, TypeAdapter
from starlette.routing import Route

if TYPE_CHECKING:
    from .app import QuickMCP

__all__ = ["OpenAPI", "Param", "tool"]

F = TypeVar("F", bound=Callable[..., Any])

_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")


class _ToolSchema(NamedTuple):
    """A tool's argument schema, named by the tool."""

    name: str


def tool(name: str) -> _ToolSchema:
    """The argument schema of the registered tool ``name``, for a route's ``body``."""
    return _ToolSchema(name)


# A pydantic type (``list[M]`` counts), a raw JSON schema, or a tool's.
Shape = type | dict[str, Any] | _ToolSchema


@dataclass(frozen=True)
class Param:
    """A query or header parameter of a route.

    ``schema`` is what a ``body`` takes: a model class, a type pydantic can describe or
    a JSON Schema dict.
    """

    name: str
    in_: str = "query"
    schema: Shape = str
    required: bool = False
    description: str | None = None


@dataclass(frozen=True)
class _Route:
    """One declared route."""

    methods: tuple[str, ...]
    path: str
    endpoint: Callable[..., Any]
    body: Shape | None = None
    body_required: bool = True
    response: Shape | None = None
    responses: Mapping[int, tuple[str, Shape | None]] = field(default_factory=dict)
    errors: Mapping[int, str] = field(default_factory=dict)
    parameters: tuple[Param, ...] = ()
    tags: tuple[str, ...] = ()
    public: bool = False
    include_in_schema: bool = True
    mcp_tool: str | None = None
    mcp_resource: str | None = None
    media_type: str = "application/json"
    # The built-in routes answer YAML or a schema; ``mcp.route`` describes JSON answers.
    response_media_type: str = "application/json"


class _Routes:
    """A server's declared routes and registered models, in declaration order."""

    def __init__(self) -> None:
        self.routes: list[_Route] = []
        self.models: list[type[BaseModel]] = []
        # Counts every change to what the document is built from, the servers included,
        # so a built document knows when it is stale.
        self.version = 0

    def add(self, route: _Route) -> None:
        self.routes.append(route)
        self.version += 1

    def schema(self, model: type[BaseModel]) -> None:
        self.models.append(model)
        self.version += 1


def _declare(
    mcp: QuickMCP,
    method: str | Sequence[str],
    path: str,
    fn: F,
    **fields: Any,
) -> F:
    """Serves ``fn`` at ``path`` through ``custom_route`` and records it."""
    given = [method] if isinstance(method, str) else list(method)
    if not given:
        raise ValueError("route needs at least one method")
    methods = tuple(m.upper() for m in given)
    for m in methods:
        if m not in _METHODS:
            raise ValueError(f"route method '{m}' is not one of {', '.join(_METHODS)}")
    seen: set[str] = set()
    for m in methods:
        if m in seen:
            raise ValueError(f"route {m} {path} is declared twice")
        seen.add(m)
    in_path = set(re.findall(r"{(\w+)(?::\w+)?}", path))
    named: set[tuple[str, str]] = set()
    for param in fields.get("parameters", ()):
        if param.in_ not in ("query", "header"):
            raise ValueError(
                f"parameter '{param.name}' is in '{param.in_}', not query or header"
            )
        if (param.in_, param.name) in named:
            raise ValueError(f"parameter {param.in_} '{param.name}' is declared twice")
        named.add((param.in_, param.name))
        if param.name in in_path:
            raise ValueError(f"parameter '{param.name}' is also a path parameter")
    held = {(m, r.path) for r in mcp._routes.routes for m in r.methods}
    for m in methods:
        if (m, path) in held:
            raise ValueError(f"route {m} {path} is declared twice")
    mcp.server.custom_route(
        path,
        methods=list(methods),
        include_in_schema=fields.get("include_in_schema", True),
    )(fn if fields.get("public", False) else _checked(mcp, fn))
    # The handler itself is recorded, so the check leaves the document as it was.
    mcp._routes.add(_Route(methods, path, fn, **fields))
    return fn


def _checked(mcp: QuickMCP, fn: F) -> F:
    """``fn``, run only for a request sign-in lets in (AUTH-13)."""
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def checked(request: Any) -> Any:
            from . import _signin

            denied = _signin.refused(mcp, request)
            return denied if denied is not None else await fn(request)

    else:
        # Starlette runs a plain handler in a thread; so does the check.

        @functools.wraps(fn)
        def checked(request: Any) -> Any:
            from . import _signin

            denied = _signin.refused(mcp, request)
            return denied if denied is not None else fn(request)

    return checked  # type: ignore[return-value]


def _refuse_served_twice(
    mcp: QuickMCP,
    paths: Collection[str],
    owned: Sequence[Any],
    owner: str,
    hint: str = "",
) -> None:
    """Raise ``ValueError`` for a route on ``paths`` that ``owned`` does not hold."""
    # One of the two places quick-mcp touches FastMCP's private list; `_unlisted` is the
    # other.
    for route in getattr(mcp.server, "_additional_http_routes", ()):
        path = getattr(route, "path", None)
        if path in paths and getattr(route, "endpoint", None) not in owned:
            methods = sorted(set(getattr(route, "methods", None) or ()) - {"HEAD"})
            method = methods[0] if methods else "GET"
            raise ValueError(
                f"route {method} {path} is served twice: "
                f"the {owner} built-in owns it{hint}"
            )


def _unlisted(mcp: QuickMCP) -> list[tuple[str, str]]:
    """``(methods, path)`` of each schema-listed HTTP route no ``route`` declared."""
    held = {r.endpoint for r in mcp._routes.routes}
    # The other place quick-mcp touches FastMCP's private list.
    return [
        # Starlette adds HEAD to a GET route; it isn't a method the route declared.
        (", ".join(sorted(set(route.methods or ()) - {"HEAD"})), route.path)
        for route in mcp.server._additional_http_routes
        if isinstance(route, Route)
        and route.endpoint not in held
        # A checked route serves a wrapper of the handler it recorded (`_checked`).
        and getattr(route.endpoint, "__wrapped__", None) not in held
        and route.include_in_schema
    ]


class Error(BaseModel):
    """The body of an answer a route's ``errors`` describe."""

    error: str
    detail: str | None = None


class _About(NamedTuple):
    """What a server's distribution says of it."""

    version: str | None
    summary: str | None
    license: str | None
    repository: tuple[str, str] | None


def _about(distribution: str | None) -> _About:
    """The distribution's version, summary, license expression and GitHub repository.

    A missing distribution, or None, gives Nones.
    """
    if distribution is None:
        return _About(None, None, None, None)
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import distribution as find

    from .pyroscope import _github, _Unmappable

    try:
        dist = find(distribution)
    except PackageNotFoundError:
        return _About(None, None, None, None)
    meta = dist.metadata
    try:
        repository = _github(dist)
    except _Unmappable:
        repository = None
    return _About(
        dist.version or None,
        meta["Summary"],
        meta["License-Expression"],
        repository,
    )


_BEARER = {"type": "http", "scheme": "bearer"}


def _security(auth: Any) -> dict[str, dict[str, Any]]:
    """The security schemes ``auth`` implies, by name.

    A token verifier is ``bearer``, an OIDC proxy or ``OidcAuth``'s verifier ``oidc``, a
    ``MultiAuth`` the union of its server's and its verifiers', and any other provider
    ``bearer``.
    """
    if auth is None:
        return {}
    from fastmcp.server.auth import MultiAuth
    from fastmcp.server.auth.oidc_proxy import OIDCProxy

    from ._oidc import OidcVerifier

    if isinstance(auth, MultiAuth):
        found: dict[str, dict[str, Any]] = {}
        for part in (auth.server, *auth.verifiers):
            found.update(_security(part))
        return found
    issuer = None
    if isinstance(auth, OIDCProxy):
        issuer = auth.oidc_config.issuer
    elif isinstance(auth, OidcVerifier):
        issuer = auth.issuer
    if issuer is not None:
        return {
            "oidc": {
                "type": "openIdConnect",
                "openIdConnectUrl": f"{str(issuer).rstrip('/')}"
                "/.well-known/openid-configuration",
            }
        }
    # A TokenVerifier, and any other provider: open call 5's fallback.
    return {"bearer": dict(_BEARER)}


_CONVERTERS: dict[str, dict[str, Any]] = {
    "str": {"type": "string"},
    "path": {"type": "string"},
    "int": {"type": "integer"},
    "float": {"type": "number"},
    "uuid": {"type": "string", "format": "uuid"},
}
_TEMPLATE = re.compile(r"{(\w+)(?::(\w+))?}")
_ORDER = ("get", "put", "post", "delete", "options", "patch")
_COMPONENTS = "#/components/schemas/"


def _untitled(node: Any) -> Any:
    """``node`` minus its ``title`` strings, which FastMCP strips and pydantic keeps."""
    if isinstance(node, dict):
        return {
            k: _untitled(v)
            for k, v in node.items()
            if not (k == "title" and isinstance(v, str))
        }
    if isinstance(node, list):
        return [_untitled(v) for v in node]
    return node


def _repoint(node: Any) -> Any:
    """A copy of ``node`` whose ``#/$defs/`` references are component references."""
    if isinstance(node, dict):
        return {
            k: (
                _COMPONENTS + v.removeprefix("#/$defs/")
                if k == "$ref" and isinstance(v, str) and v.startswith("#/$defs/")
                else _repoint(v)
            )
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_repoint(v) for v in node]
    return node


def _refs(node: Any) -> set[str]:
    if isinstance(node, dict):
        found = {node["$ref"]} if isinstance(node.get("$ref"), str) else set()
        for value in node.values():
            found |= _refs(value)
        return found
    if isinstance(node, list):
        return set().union(*(_refs(v) for v in node)) if node else set()
    return set()


def _docstring(fn: Callable[..., Any]) -> tuple[str | None, str | None]:
    """The first line of ``fn``'s docstring and the rest of it."""
    text = inspect.getdoc(fn)
    if not text:
        return None, None
    first, _, rest = text.partition("\n")
    return first.strip() or None, rest.strip() or None


class OpenAPI:
    """A server's OpenAPI 3.1 document, built from its routes and models."""

    def __init__(self, mcp: QuickMCP) -> None:
        self._mcp = mcp
        self._doc: dict[str, Any] | None = None
        self._built_at = -1

    async def document(self) -> dict[str, Any]:
        """The document, built on first call and again when the routes have changed."""
        registry = self._mcp._routes
        if self._doc is None or self._built_at != registry.version:
            version = registry.version
            self._doc = await self._build()
            self._built_at = version
        return copy.deepcopy(self._doc)

    def config_schema(self) -> dict[str, Any]:
        """The config's JSON Schema as the server composed it, a new dict each call.

        With a GitHub repository in the distribution's metadata it has an ``$id``.
        """
        schema = self._mcp._schema()
        repository = _about(self._mcp.distribution).repository
        if repository is None:
            return schema
        owner, name = repository
        return {
            "$id": f"https://raw.githubusercontent.com/{owner}/{name}"
            "/HEAD/generated/config.schema.json",
            **schema,
        }

    async def written(self) -> dict[str, Any]:
        """A copy of the document whose ``info.version`` is ``0.0.0``."""
        doc = copy.deepcopy(await self.document())
        doc["info"]["version"] = "0.0.0"
        return doc

    async def _tool(self, route: _Route, name: str) -> Any:
        from fastmcp.exceptions import NotFoundError

        try:
            found = await self._mcp.get_tool(name)
        except NotFoundError:
            found = None
        if found is None:
            raise ValueError(
                f"route {route.methods[0]} {route.path} names tool '{name}', "
                "which is not registered"
            )
        return found

    async def _build(self) -> dict[str, Any]:
        mcp = self._mcp
        registry = mcp._routes
        routes = [r for r in registry.routes if r.include_in_schema]
        inputs: list[tuple[int, str, TypeAdapter[Any]]] = []
        raw: dict[int, dict[str, Any]] = {}
        slots = 0

        async def slot(
            route: _Route | None, shape: Any, mode: str, output: bool
        ) -> int:
            nonlocal slots
            slots += 1
            if isinstance(shape, _ToolSchema) and route is not None:
                found = await self._tool(route, shape.name)
                schema = found.output_schema if output else found.parameters
                raw[slots] = copy.deepcopy(schema) if schema else {}
            elif isinstance(shape, dict):
                raw[slots] = copy.deepcopy(shape)
            else:
                inputs.append((slots, mode, TypeAdapter(shape)))
            return slots

        plans = []
        for route in routes:
            if route.mcp_tool is not None:
                await self._tool(route, route.mcp_tool)
            plan: dict[str, Any] = {
                "route": route,
                "body": None
                if route.body is None
                else await slot(route, route.body, "validation", False),
                "response": None
                if route.response is None
                else await slot(route, route.response, "serialization", True),
                "responses": {
                    code: (
                        text,
                        None
                        if shape is None
                        else await slot(route, shape, "serialization", True),
                    )
                    for code, (text, shape) in route.responses.items()
                },
                "parameters": [
                    (param, await slot(route, param.schema, "validation", False))
                    for param in route.parameters
                ],
            }
            plans.append(plan)
        error = await slot(None, Error, "serialization", True)
        for model in registry.models:
            await slot(None, model, "serialization", True)

        keyed, defs = TypeAdapter.json_schemas(
            inputs, ref_template=_COMPONENTS + "{model}"
        )
        schemas: dict[str, dict[str, Any]] = dict(defs.get("$defs", {}))
        shape_of = {key: schema for (key, _), schema in keyed.items()}

        def lift(schema: dict[str, Any]) -> dict[str, Any]:
            schema = dict(schema)
            for name, sub in schema.pop("$defs", {}).items():
                sub = _repoint(sub)
                if name in schemas and _untitled(schemas[name]) != _untitled(sub):
                    raise ValueError(f"schema {name} is defined twice")
                schemas.setdefault(name, sub)
            return _repoint(schema)

        for key in sorted(raw):
            shape_of[key] = lift(raw[key])

        about = _about(mcp.distribution)
        info: dict[str, Any] = {"title": mcp.server.name, "version": mcp.server.version}
        if about.summary:
            info["description"] = about.summary
        if about.license:
            info["license"] = {"name": about.license, "identifier": about.license}
        doc: dict[str, Any] = {"openapi": "3.1.0", "info": info}
        if mcp._openapi_servers:
            doc["servers"] = copy.deepcopy(mcp._openapi_servers)

        security = _security(mcp.auth)
        paths: dict[str, dict[str, Any]] = {}
        ids: dict[str, tuple[str, str]] = {}
        for plan in plans:
            route: _Route = plan["route"]
            written = _TEMPLATE.sub(lambda m: "{" + m.group(1) + "}", route.path)
            summary, details = _docstring(route.endpoint)
            for method in route.methods:
                op_id = route.endpoint.__name__
                if len(route.methods) > 1:
                    op_id = f"{op_id}_{method.lower()}"
                if op_id in ids:
                    before = ids[op_id]
                    raise ValueError(
                        f"operationId {op_id} is used twice: by {before[0]} "
                        f"{before[1]} "
                        f"and {method} {route.path}"
                    )
                ids[op_id] = (method, route.path)
                op: dict[str, Any] = {"operationId": op_id}
                if summary:
                    op["summary"] = summary
                if details:
                    op["description"] = details
                if route.tags:
                    op["tags"] = list(route.tags)
                if route.mcp_tool is not None:
                    op["x-mcp-tool"] = route.mcp_tool
                if route.mcp_resource is not None:
                    op["x-mcp-resource"] = route.mcp_resource
                params = [
                    {
                        "name": name,
                        "in": "path",
                        "required": True,
                        "schema": dict(
                            _CONVERTERS.get(conv or "str", _CONVERTERS["str"])
                        ),
                    }
                    for name, conv in _TEMPLATE.findall(route.path)
                ]
                for param, key in plan["parameters"]:
                    entry: dict[str, Any] = {
                        "name": param.name,
                        "in": param.in_,
                        "required": param.required,
                    }
                    if param.description:
                        entry["description"] = param.description
                    entry["schema"] = shape_of[key]
                    params.append(entry)
                if params:
                    op["parameters"] = params
                if plan["body"] is not None:
                    op["requestBody"] = {
                        "required": route.body_required,
                        "content": {
                            route.media_type: {"schema": shape_of[plan["body"]]}
                        },
                    }
                responses: dict[int, dict[str, Any]] = {}
                if plan["response"] is not None or not route.responses:
                    responses[200] = {"description": summary or "OK"}
                    if plan["response"] is not None:
                        responses[200]["content"] = {
                            route.response_media_type: {
                                "schema": shape_of[plan["response"]]
                            }
                        }
                for code, (text, key) in plan["responses"].items():
                    responses[code] = {"description": text}
                    if key is not None:
                        responses[code]["content"] = {_JSON: {"schema": shape_of[key]}}
                for code, text in route.errors.items():
                    responses[code] = {
                        "description": text,
                        "content": {_JSON: {"schema": shape_of[error]}},
                    }
                op["responses"] = {str(c): responses[c] for c in sorted(responses)}
                if security:
                    op["security"] = (
                        [] if route.public else [{name: []} for name in security]
                    )
                paths.setdefault(written, {})[method.lower()] = op
        doc["paths"] = {
            path: {m: item[m] for m in _ORDER if m in item}
            for path, item in sorted(paths.items())
        }
        components: dict[str, Any] = {"schemas": dict(sorted(schemas.items()))}
        if security:
            components["securitySchemes"] = security
        else:
            doc["security"] = []
        doc["components"] = components
        for ref in sorted(_refs(doc)):
            if ref.startswith(_COMPONENTS):
                name = ref.removeprefix(_COMPONENTS)
                if name not in schemas:
                    raise ValueError(f"schema {name} is referenced but not defined")
        return doc


_JSON = "application/json"


def _yaml(doc: dict[str, Any]) -> str:
    """The document as YAML, in the order it was built."""
    return yaml.safe_dump(doc, sort_keys=False, width=100, allow_unicode=True)


def _json(doc: dict[str, Any]) -> str:
    """The document as JSON, with a trailing newline."""
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
