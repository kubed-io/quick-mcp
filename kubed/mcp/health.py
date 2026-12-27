"""The health built-in, ``HealthComponent``, and the probes' models and logic:
``/started``, ``/health``, ``/ready`` and their access lines."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

import anyio
from pydantic import BaseModel, ConfigDict, Field, create_model

from ._config import _STAMP
from .components import Component, Readiness

if TYPE_CHECKING:
    from .app import QuickMCP

__all__ = ["HealthComponent"]

log = logging.getLogger(__name__)

clock = time.monotonic

# The probes' paths, whose access lines are left out of the log (HLT-6).
_PROBES = frozenset({"/started", "/health", "/ready"})


class Started(BaseModel):
    """Whether every component has started."""

    status: Literal["starting", "started"]


class Ready(BaseModel):
    """Each component's readiness and the worst of them."""

    status: Literal["ok", "degraded", "failed"]
    components: dict[str, Readiness]


class HealthConfig(BaseModel):
    """The config's connections, and the references whose last read failed, counted
    by the item that holds each (HLT-11)."""

    connections: list[str]
    failed: dict[str, int]


class ComponentFailed(BaseModel):
    """What ``/health`` reports for a component whose ``health()`` failed."""

    status: Literal["failed"]
    detail: None = None


def _keys(
    parts: Sequence[tuple[Component, BaseModel | None]],
) -> list[tuple[str, Component, BaseModel | None]]:
    """Each component with its key: its ``name``, else its section's, else its class.

    A later component of a key already taken gets ``-2``, ``-3``.
    """
    taken: dict[str, int] = {}
    keyed: list[tuple[str, Component, BaseModel | None]] = []
    for component, section in parts:
        key = component.name
        if key is None and section is not None:
            key = getattr(type(section), _STAMP, None)
        if key is None:
            key = type(component).__name__
        taken[key] = taken.get(key, 0) + 1
        if taken[key] > 1:
            key = f"{key}-{taken[key]}"
        keyed.append((key, component, section))
    return keyed


def _health_model(keyed: Mapping[str, type[BaseModel] | None]) -> type[BaseModel]:
    """The ``/health`` answer: a ``components`` model with an optional field per key,
    and the optional ``config`` (HLT-11)."""
    # A key is only ever an alias: as a field name it could be private or shadow a
    # model attribute. A failed component reports ``ComponentFailed``, not its model.
    fields: dict[str, Any] = {
        f"c{n}": (
            (model if model is not None else dict[str, Any]) | ComponentFailed | None,
            Field(None, alias=key),
        )
        for n, (key, model) in enumerate(keyed.items())
    }
    components = create_model(
        "HealthComponents",
        __config__=ConfigDict(populate_by_name=True),
        **fields,
    )
    return create_model(
        "Health",
        status=(Literal["ok"], ...),
        name=(str, ...),
        version=(str, ...),
        components=(components, Field(...)),
        config=(HealthConfig | None, Field(None)),
    )


class _Health:
    """What ``/health`` reports for one server."""

    def __init__(self, mcp: QuickMCP, ready_timeout: float, ready_ttl: float) -> None:
        self._mcp = mcp
        self._ready_timeout = ready_timeout
        self._ready_ttl = ready_ttl
        self._lock = anyio.Lock()
        self._cached: tuple[int, dict[str, Any]] | None = None
        self._ended = 0.0
        self._runs = 0
        self._version = mcp.server.version

    def reset(self) -> None:
        """Forgets the last answer, so a new lifespan answers from its own."""
        self._cached = None

    def report(self) -> dict[str, Any]:
        mcp = self._mcp
        components: dict[str, Any] = {}
        for key, component, section in _keys(mcp._parts):
            try:
                reported = component.health(section)
                if isinstance(reported, BaseModel):
                    reported = reported.model_dump(mode="json")
            except Exception as error:  # noqa: BLE001  # logged by type only, never its text
                log.error(
                    "%s health() raised %s",
                    type(component).__name__,
                    type(error).__name__,
                )
                components[key] = {"status": "failed", "detail": None}
                continue
            if reported is None:
                continue
            components[key] = reported
        answer = {
            "status": "ok",
            "name": mcp.server.name,
            "version": self._version,
            "components": components,
        }
        connections = mcp.connections
        config = mcp._references.health(connections._prefixes, connections._registered)
        if config is not None:
            answer["config"] = config
        return answer

    async def readiness(self) -> tuple[int, dict[str, Any]]:
        """The ``/ready`` code and body: each ``ready()`` run at once, cached."""
        if self._mcp._live <= 0:
            return 503, {"status": "failed", "components": {}}
        arrived = self._runs
        async with self._lock:
            # A run that ended since this probe arrived answers it, whatever the ttl.
            if self._cached is not None and (
                self._runs > arrived or clock() - self._ended < self._ready_ttl
            ):
                return self._cached
            answer = await self._run()
            self._cached = answer
            self._runs += 1
            self._ended = clock()
            return answer

    async def _run(self) -> tuple[int, dict[str, Any]]:
        timeout = self._ready_timeout
        results: dict[str, Readiness] = {}

        async def one(key: str, component: Component, section: Any) -> None:
            try:
                with anyio.move_on_after(timeout) as scope:
                    got = await component.ready(section)
                    if got is not None:
                        results[key] = (
                            got
                            if isinstance(got, Readiness)
                            else Readiness.model_validate(got)
                        )
                if scope.cancelled_caught:
                    log.error("%s ready() timed out", type(component).__name__)
                    results[key] = Readiness(
                        status="failed", detail=f"timed out after {timeout:g}s"
                    )
            except Exception as error:  # noqa: BLE001  # logged by type only, never its text
                log.error(
                    "%s ready() raised %s",
                    type(component).__name__,
                    type(error).__name__,
                )
                results[key] = Readiness(
                    status="failed", detail=f"raised {type(error).__name__}"
                )

        async with anyio.create_task_group() as tg:
            for key, component, section in _keys(self._mcp._parts):
                tg.start_soon(one, key, component, section)
        order = ("ok", "degraded", "failed")
        status = max(
            (r.status for r in results.values()), key=order.index, default="ok"
        )
        body = {
            "status": status,
            "components": {
                key: results[key].model_dump(mode="json")
                for key, _, _ in _keys(self._mcp._parts)
                if key in results
            },
        }
        return (503 if status == "failed" else 200), body


def _seconds(name: str, value: object, *, zero: bool) -> float:
    """``value`` as seconds: above 0, or 0 or more when ``zero``."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise ValueError(
            f"{name}= takes a number of seconds, got {type(value).__name__}"
        )
    # The first line catches NaN (it fails every comparison) and a value under the
    # bound, -inf and a huge negative int included; the second catches +inf.
    # Comparisons never overflow, even on a huge int.
    if not (value >= 0 if zero else value > 0) or value == math.inf:
        bound = "0 or more" if zero else "above 0"
        raise ValueError(
            f"{name}= must be a finite number of seconds"
            f"{',' if zero else ''} {bound}, got {value!r}"
        )
    # Past the bound but too big to hold: an int past a float.
    try:
        return float(value)
    except OverflowError:
        raise ValueError(f"{name}= is too large, got {value!r}") from None


class HealthComponent(Component):
    """The health built-in: the public ``/started``, ``/health`` and ``/ready`` probes.

    ``ready_timeout`` is the seconds each component's ``ready()`` gets, and
    ``ready_ttl`` the seconds an answer of ``/ready`` is reused (0 reuses none). Every
    server has one; a server that wants other timings passes its own in
    ``components=``, which takes the built-in's place.
    """

    name = "health"

    def __init__(self, *, ready_timeout: float = 5, ready_ttl: float = 2) -> None:
        self._ready_timeout = _seconds("ready_timeout", ready_timeout, zero=False)
        self._ready_ttl = _seconds("ready_ttl", ready_ttl, zero=True)
        self._mcp: QuickMCP | None = None
        self._owned: list[Any] = []
        self._probes: Any = None

    async def start(self, section: BaseModel | None) -> None:
        # Every lifespan answers /ready from its own run, not the last one's.
        if self._probes is not None:
            self._probes.reset()
        # A route another part put on a probe's path would be shadowed: refuse the boot.
        if self._mcp is None:
            return
        from .openapi import _refuse_served_twice

        _refuse_served_twice(self._mcp, _PROBES, self._owned, "health")

    def register(self, mcp: QuickMCP, section: BaseModel | None) -> None:
        from starlette.responses import JSONResponse, Response

        if self._mcp is not None and self._mcp is not mcp:
            raise ValueError(
                "this HealthComponent already serves another server's probes: "
                "give each server its own"
            )
        self._mcp = mcp
        from .openapi import _declare

        probes = self._probes = _Health(mcp, self._ready_timeout, self._ready_ttl)
        shape = _health_model(
            {key: part.health_model for key, part, _ in _keys(mcp._parts)}
        )

        async def started(request: Any) -> Response:
            """Whether every component has started: 503 until it has."""
            live = mcp._live > 0
            return JSONResponse(
                {"status": "started" if live else "starting"},
                status_code=200 if live else 503,
            )

        async def health(request: Any) -> Response:
            """What each component reports; 200 for as long as the server serves."""
            return JSONResponse(probes.report())

        async def ready(request: Any) -> Response:
            """Whether every component can serve now: 503 when one has failed."""
            code, body = await probes.readiness()
            return JSONResponse(body, status_code=code)

        self._owned = [started, health, ready]
        _declare(
            mcp,
            "GET",
            "/started",
            started,
            response=Started,
            responses={503: ("Starting", Started)},
            public=True,
            tags=("probes",),
        )
        _declare(
            mcp,
            "GET",
            "/health",
            health,
            response=shape,
            public=True,
            tags=("probes",),
        )
        _declare(
            mcp,
            "GET",
            "/ready",
            ready,
            response=Ready,
            responses={503: ("Not ready", Ready)},
            public=True,
            tags=("probes",),
        )
        _quiet_probes()


class _ProbeFilter(logging.Filter):
    """Drops uvicorn's access line for a probe's path."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            return args[2].split("?", 1)[0] not in _PROBES
        return True


def _quiet_probes() -> None:
    """Adds the probes' filter to ``uvicorn.access``, once per process."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _ProbeFilter) for f in access.filters):
        access.addFilter(_ProbeFilter())
