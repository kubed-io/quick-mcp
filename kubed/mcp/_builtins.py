"""The sections every server has, ``serving``, ``telemetry``, ``delivery``,
``logging``, ``openapi``, ``health`` and ``store``, and the components that take them.

``_config`` composes ``BUILTINS`` first in every config, so each server reads them, and
``config_schema()`` shows them, with no ``QuickMCP``. A server changes one by
subclassing it under the same key. ``_builtin_components`` makes each server's own
components for them, registered and started before the server's. This module imports
no FastMCP.
"""

from __future__ import annotations

import functools
import logging
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel, SecretStr, field_validator

from ._config import Config, Field, config
from .components import Component
from .logs import LOGS, LoggingSettings, Logs
from .redis import Redis, RedisSettings
from .telemetry import (
    TelemetrySettings,
    _call_metrics,
    _Signals,
    _start_line,
    _start_signals,
    log,
)

if TYPE_CHECKING:
    from .app import QuickMCP


def _scheme(url: str) -> str:
    """The store URL's scheme, one the group ``stores.mcp.kubed.io`` answers: an entry
    name, else a scheme an engine lists. Any other is a ``ValueError`` listing the
    installed names."""
    from .store import STORES

    scheme = url.partition("://")[0] if "://" in url else ""
    try:
        STORES.for_url(url)
    except LookupError:
        names = [f"{name}://" for name in STORES.schemes]
        listed = (
            ", ".join(names[:-1]) + " or " + names[-1] if len(names) > 1 else names[0]
        )
        raise ValueError(f"unknown scheme {scheme!r}; use {listed}") from None
    return scheme


def _checked(url: str) -> str:
    """``_scheme`` for a config value: a stale install is a ``ValueError`` the config
    layer names the field of."""
    try:
        return _scheme(url)
    except RuntimeError as error:
        raise ValueError(str(error)) from None


@config("serving")
class ServingSettings(Config):
    """How ``QuickMCP.run()`` serves.

    A server changes a default by subclassing it, marked ``@config("serving")``, and
    restates ``Field(default, env=..., arg=...)`` on each field it changes: a field
    redefined without its names is refused.
    """

    transport: Literal["stdio", "http", "sse", "streamable-http"] = Field(
        "stdio",
        doc="The transport FastMCP serves on.",
        env="TRANSPORT",
        arg="--transport",
    )
    host: str = Field(
        "127.0.0.1",
        doc="The address an HTTP transport listens on.",
        env="HOST",
        arg="--host",
    )
    port: int = Field(
        8000,
        doc="The port an HTTP transport listens on.",
        env="PORT",
        arg="--port",
    )
    graceful_timeout: float = Field(
        15,
        ge=0,
        doc=(
            "Seconds in-flight HTTP requests get to finish when the server stops; "
            "a stop by signal ends listen streams at once, a programmatic stop waits "
            "up to graceful_timeout for them. stdio doesn't read it."
        ),
        env="GRACEFUL_TIMEOUT",
        arg="--graceful-timeout",
    )


@config("delivery")
class DeliverySettings(Config):
    """The config's defaults for the delivery inputs: None leaves the built-in one.

    Each is a lax string, and ``max`` may be a whole number too, checked when the server
    is built: a value its input doesn't take is warned once and ignored, and the next
    level answers.
    """

    resources: str | None = Field(
        None,
        doc="Whether the client reads resources, on, or takes them as tools, off.",
        env="DELIVERY_RESOURCES",
        arg="--delivery-resources",
    )
    listed: str | None = Field(
        None,
        doc="What resources/list shows, a comma string of skills, prompts and agents.",
        env="DELIVERY_LISTED",
        arg="--delivery-listed",
    )
    via: str | None = Field(
        None,
        doc="How the client takes the plugins: mcp, extension or local.",
        env="DELIVERY_VIA",
        arg="--delivery-via",
    )
    max: str | int | None = Field(
        None,
        doc="How many skills a listing shows, a whole number or all for no cap; "
        "it counts skills only.",
        env="DELIVERY_MAX",
        arg="--delivery-max",
    )

    @field_validator("max", mode="before")
    @classmethod
    def _not_coerced(cls, value: object) -> object:
        """A bool or float is kept as text, which ``max`` warns and ignores: lax mode
        would coerce it to an int it isn't (``true`` to 1)."""
        return str(value) if isinstance(value, bool | float) else value


@config("openapi")
class OpenAPISettings(Config):
    """Whether the server serves its OpenAPI document and config schema, and what the
    document says of the server.

    With ``enabled`` false the document isn't served, and the routes still are.
    """

    enabled: bool = Field(
        True,
        doc="Whether the server serves its OpenAPI document and config schema.",
        env="OPENAPI_ENABLED",
        arg="--openapi-enabled",
    )
    title: str | None = Field(
        None,
        doc="The document's title; the server's name when unset.",
        env="OPENAPI_TITLE",
        arg="--openapi-title",
    )
    description: str | None = Field(
        None,
        doc="The document's description; the distribution's summary when unset.",
        env="OPENAPI_DESCRIPTION",
        arg="--openapi-description",
    )
    servers: list[dict[str, Any]] = Field(
        default_factory=list,
        doc="The document's servers, as OpenAPI writes them.",
        env="OPENAPI_SERVERS",
        arg="--openapi-servers",
    )


@config("health")
class HealthSettings(Config):
    """How the readiness probe runs the components' ``ready()``."""

    ready_timeout: float = Field(
        5,
        gt=0,
        doc="Seconds each component's ready() gets before it counts as failed.",
        env="HEALTH_READY_TIMEOUT",
        arg="--health-ready-timeout",
    )
    ready_ttl: float = Field(
        2,
        ge=0,
        doc="Seconds an answer of the readiness probe is reused; 0 reuses none.",
        env="HEALTH_READY_TTL",
        arg="--health-ready-ttl",
    )


@config("store")
class StoreSettings(Config):
    """Where the server's ``Store`` keeps its values, and under what prefix.

    ``memory://`` keeps them in the process; ``redis://`` and ``rediss://`` keep them on
    a Redis server. Both need ``kubed-mcp[store]``. The store is opened when a tool asks
    for it, and at start-up on Redis, so an unreachable server fails the boot.
    """

    url: SecretStr = Field(
        SecretStr("memory://"),
        doc="The store's engine: memory://, redis:// or rediss://, with credentials.",
        env="STORE_URL",
        arg="--store-url",
    )
    prefix: str | None = Field(
        None,
        min_length=1,
        doc="The prefix of every key the store writes; the server's name when unset.",
        env="STORE_PREFIX",
        arg="--store-prefix",
    )

    @field_validator("url", mode="after")
    @classmethod
    def _known_scheme(cls, value: SecretStr) -> SecretStr:
        _checked(value.get_secret_value())
        return value


BUILTINS: tuple[type[BaseModel], ...] = (
    ServingSettings,
    TelemetrySettings,
    DeliverySettings,
    LoggingSettings,
    OpenAPISettings,
    HealthSettings,
    RedisSettings,
    StoreSettings,
)


class _ServingComponent(Component):
    """Takes ``serving``, which ``QuickMCP.run()`` reads: it does nothing else."""

    section = ServingSettings


class TelemetryHealth(BaseModel):
    """The signals that are on."""

    signals: list[Literal["profiles", "otel"]]


class _TelemetryComponent(Component):
    """Takes ``telemetry``: the call metrics at registration, the signals while serving.

    Off imports nothing: neither FastMCP's metrics nor a signal's package. Registration
    always keeps a ``subscriptions/listen`` stream out of the server spans (TEL-22).

    The lifespan may be entered again before an earlier entry has exited, so each
    start's handle is kept on a stack, None when another start owns the process's
    signals, and each stop takes one off. The owning handle is stopped by the last
    stop, whichever entry exits last.
    """

    section = TelemetrySettings
    health_model = TelemetryHealth

    def __init__(self, name: str) -> None:
        self._name = name
        self._signals: list[_Signals | None] = []

    def register(self, mcp: QuickMCP, section: BaseModel | None) -> None:
        # A listen stream is the client's connection, not an operation (TEL-22): left
        # out of the server spans whatever the settings, as FastMCP traces under any
        # tracer provider.
        from ._listen import _leave_listen_untraced

        _leave_listen_untraced(mcp.server)
        # Outermost, ahead of the scopes, to record what the client received, the
        # call slot's teardown included (TEL-16).
        metrics = _call_metrics(cast("TelemetrySettings | None", section))
        if metrics is not None:
            mcp.server.middleware.insert(0, metrics)
            # Inside the pin and the prefix, the one place a read's plain URI is seen.
            metrics.observe(mcp.server, mcp._plugins)

    async def start(self, section: BaseModel | None) -> None:
        # Never raises (TEL-6). None when another start owns the process's signals.
        settings = cast("TelemetrySettings | None", section)
        signals = _start_signals(self._name, settings)
        self._signals.append(signals)
        log.info("%s", _start_line(signals, settings))

    def health(self, section: BaseModel | None) -> TelemetryHealth:
        # A start another one owns the signals for holds None: it reports none.
        on: list[Literal["profiles", "otel"]] = []
        for signals in self._signals:
            if signals is None:
                continue
            if signals._profiles is not None and "profiles" not in on:
                on.append("profiles")
            if signals._otel is not None and "otel" not in on:
                on.append("otel")
        return TelemetryHealth(signals=on)

    async def stop(self) -> None:
        signals = self._signals.pop() if self._signals else None
        if signals is not None:
            signals.stop()


class _DeliveryComponent(Component):
    """Takes ``delivery``, which the server's resolver reads: it does nothing else."""

    section = DeliverySettings


class _LoggingComponent(Component):
    """Takes ``logging``, which ``QuickMCP`` and ``run()`` read: nothing else."""

    section = LoggingSettings

    def register(self, mcp: QuickMCP, section: BaseModel | None) -> None:
        # One per process: two servers share it, and Inject[Logs] is it.
        mcp.singleton(Logs, instance=LOGS)


class _OpenAPIComponent(Component):
    """Takes ``openapi``: the ``OpenAPI`` singleton, and with ``enabled`` the public
    routes that serve the document and the config schema.

    Starting warns, once per path, of a route served with ``custom_route`` that the
    document leaves out (OAS-5). Off, it warns nothing.
    """

    section = OpenAPISettings

    def __init__(self) -> None:
        self._mcp: QuickMCP | None = None
        self._warned: set[str] = set()

    def register(self, mcp: QuickMCP, section: BaseModel | None) -> None:
        from .openapi import OpenAPI, _declare, _yaml

        self._mcp = mcp
        mcp.singleton(OpenAPI, lambda: OpenAPI(mcp))
        if not cast("OpenAPISettings", section).enabled:
            return

        from starlette.responses import JSONResponse, Response

        async def api() -> OpenAPI:
            return cast(OpenAPI, await mcp._container.resolve(OpenAPI))

        async def openapi_yaml(request: Any) -> Response:
            """The OpenAPI document, as YAML."""
            return Response(
                _yaml(await (await api()).document()), media_type="application/yaml"
            )

        async def openapi_json(request: Any) -> Response:
            """The OpenAPI document, as JSON."""
            return JSONResponse(await (await api()).document())

        async def config_schema_json(request: Any) -> Response:
            """The config's JSON Schema, with the server's components' sections."""
            return JSONResponse(
                (await api()).config_schema(), media_type="application/schema+json"
            )

        _declare(
            mcp,
            "GET",
            "/openapi.yaml",
            openapi_yaml,
            response={"type": "string"},
            response_media_type="application/yaml",
            public=True,
        )
        _declare(
            mcp,
            "GET",
            "/openapi.json",
            openapi_json,
            response={"type": "object"},
            public=True,
        )
        _declare(
            mcp,
            "GET",
            "/config.schema.json",
            config_schema_json,
            response={"type": "object"},
            response_media_type="application/schema+json",
            public=True,
        )

    async def start(self, section: BaseModel | None) -> None:
        if self._mcp is None or not cast("OpenAPISettings", section).enabled:
            return
        from .openapi import _unlisted

        for methods, path in _unlisted(self._mcp):
            if path in self._warned:
                continue
            self._warned.add(path)
            logging.getLogger("kubed.mcp.openapi").warning(
                "%s %s is served but not described: declare it with mcp.route, "
                "or pass include_in_schema=False",
                methods,
                path,
            )


class _HealthComponent(Component):
    """Takes ``health``: the public ``/started``, ``/health`` and ``/ready`` probes."""

    section = HealthSettings

    def __init__(self) -> None:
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
        from .health import _PROBES

        for route in getattr(self._mcp.server, "_additional_http_routes", ()):
            path = getattr(route, "path", None)
            if path in _PROBES and getattr(route, "endpoint", None) not in self._owned:
                methods = sorted(set(getattr(route, "methods", None) or ()) - {"HEAD"})
                methods = methods or ["GET"]
                raise ValueError(
                    f"route {methods[0]} {path} is served twice: "
                    "the health built-in owns it"
                )

    def register(self, mcp: QuickMCP, section: BaseModel | None) -> None:
        from starlette.responses import JSONResponse, Response

        self._mcp = mcp
        from .health import Ready, Started, _Health, _health_model, _keys, _quiet_probes
        from .openapi import _declare

        probes = self._probes = _Health(mcp, cast(HealthSettings, section))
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


class _RedisComponent(Component):
    """Takes ``redis``: registers the ``Redis`` singleton. Nothing connects, or imports
    a Redis module, until something asks it for a client."""

    section = RedisSettings

    def register(self, mcp: QuickMCP, section: BaseModel | None) -> None:
        mcp.singleton(Redis)


class _StoreComponent(Component):
    """Takes ``store``: registers the ``Store`` and ``Bus`` singletons.

    Both take the section's URL and prefix. The ``Store`` is opened at start on Redis;
    the ``Bus`` is built on first use. Nothing is opened for ``memory://`` until a tool
    asks. The engine's module is imported when either is built, inside the factory.
    """

    section = StoreSettings

    def __init__(self, name: str) -> None:
        self._name = name
        self._container: Any = None
        self._store: type | None = None

    def register(self, mcp: QuickMCP, section: BaseModel | None) -> None:
        from .bus import Bus, _make_bus
        from .store import STORES, Store, _make_store

        settings = cast("StoreSettings", section)
        url = settings.url.get_secret_value()
        prefix = settings.prefix or self._name
        self._container = mcp._container
        self._store = Store
        mcp.add_group(STORES)
        mcp.singleton(Store, functools.partial(_make_store, url=url, prefix=prefix))
        mcp.singleton(Bus, functools.partial(_make_bus, url=url, prefix=prefix))

    async def start(self, section: BaseModel | None) -> None:
        from .store import STORES, _masked

        settings = cast("StoreSettings", section)
        url = settings.url.get_secret_value()
        logging.getLogger("kubed.mcp.store").info(
            "store: %s, prefix %s", _masked(url), settings.prefix or self._name
        )
        if STORES.for_url(url).closes:
            # Entered here, so an unreachable server fails the boot.
            await self._container.resolve(self._store)


def _builtin_components(
    name: str,
) -> tuple[Component, ...]:
    """The built-in components of the server named ``name``, made for it alone."""
    return (
        _ServingComponent(),
        _TelemetryComponent(name),
        _DeliveryComponent(),
        _LoggingComponent(),
        _OpenAPIComponent(),
        _HealthComponent(),
        _RedisComponent(),
        _StoreComponent(name),
    )
