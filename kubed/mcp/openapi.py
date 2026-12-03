"""The routes a server declares, recorded for its OpenAPI document."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar

from pydantic import BaseModel
from starlette.routing import Route

if TYPE_CHECKING:
    from .app import QuickMCP

__all__ = ["tool"]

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
class _Route:
    """One declared route."""

    methods: tuple[str, ...]
    path: str
    endpoint: Callable[..., Any]
    body: Shape | None = None
    response: Shape | None = None
    responses: Mapping[int, tuple[str, Shape | None]] = field(default_factory=dict)
    errors: Mapping[int, str] = field(default_factory=dict)
    tags: tuple[str, ...] = ()
    public: bool = False
    include_in_schema: bool = True
    mcp_tool: str | None = None
    mcp_resource: str | None = None
    media_type: str = "application/json"


class _Routes:
    """A server's declared routes and registered models, in declaration order."""

    def __init__(self) -> None:
        self.routes: list[_Route] = []
        self.models: list[type[BaseModel]] = []
        # Counts every change, so a built document knows when it is stale.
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
    methods = tuple(m.upper() for m in given)
    for m in methods:
        if m not in _METHODS:
            raise ValueError(f"route method '{m}' is not one of {', '.join(_METHODS)}")
    held = {(m, r.path) for r in mcp._routes.routes for m in r.methods}
    for m in methods:
        if (m, path) in held:
            raise ValueError(f"route {m} {path} is declared twice")
    mcp.server.custom_route(
        path,
        methods=list(methods),
        include_in_schema=fields.get("include_in_schema", True),
    )(fn)
    mcp._routes.add(_Route(methods, path, fn, **fields))
    return fn


def _unlisted(mcp: QuickMCP) -> list[tuple[str, str]]:
    """``(methods, path)`` of each schema-listed HTTP route no ``route`` declared."""
    held = {r.endpoint for r in mcp._routes.routes}
    # The second place quick-mcp touches FastMCP's private list.
    return [
        # Starlette adds HEAD to a GET route; it isn't a method the route declared.
        (", ".join(sorted(set(route.methods or ()) - {"HEAD"})), route.path)
        for route in mcp.server._additional_http_routes
        if isinstance(route, Route)
        and route.endpoint not in held
        and route.include_in_schema
    ]
