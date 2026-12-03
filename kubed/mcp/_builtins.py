"""The sections every server has, ``serving``, ``telemetry``, ``delivery`` and
``store``, and the components that take them.

``_config`` composes ``BUILTINS`` first in every config, so each server reads them, and
``config_schema()`` shows them, with no ``QuickMCP``. A server changes one by
subclassing it under the same key. ``_builtin_components`` makes each server's own
components for them, registered and started before the server's. This module imports
no FastMCP.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel, SecretStr, field_validator

from ._config import Config, Field, config
from .components import Component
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
    """The store URL's scheme, ``memory``, ``redis`` or ``rediss``; anything else is a
    ``ValueError`` naming it."""
    scheme = url.partition("://")[0] if "://" in url else ""
    if scheme not in ("memory", "redis", "rediss"):
        raise ValueError(f"unknown scheme {scheme!r}; use memory:// or redis://")
    return scheme


@config("serving")
class ServingSettings(Config):
    """How ``QuickMCP.run()`` serves, and the level it sets on the root logger.

    A server changes a default by subclassing it, marked ``@config("serving")``, and
    restates ``Field(default, env=..., arg=...)`` on each field it changes: a field
    redefined without its names is refused. The log level is read case-insensitively,
    in a subclass too.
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
    log_level: Literal["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"] = Field(
        "INFO",
        doc="The root logger's level, set when the server runs.",
        env="LOG_LEVEL",
        arg="--log-level",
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

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, value: object) -> object:
        """``info`` reads as ``INFO``, as FastMCP's own settings read it."""
        return value.upper() if isinstance(value, str) else value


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
        _scheme(value.get_secret_value())
        return value


BUILTINS: tuple[type[BaseModel], ...] = (
    ServingSettings,
    TelemetrySettings,
    DeliverySettings,
    StoreSettings,
)


class _ServingComponent(Component):
    """Takes ``serving``, which ``QuickMCP.run()`` reads: it does nothing else."""

    section = ServingSettings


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

    async def stop(self) -> None:
        signals = self._signals.pop() if self._signals else None
        if signals is not None:
            signals.stop()


class _DeliveryComponent(Component):
    """Takes ``delivery``, which the server's resolver reads: it does nothing else."""

    section = DeliverySettings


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
        from .bus import Bus
        from .store import Store

        settings = cast("StoreSettings", section)
        url = settings.url.get_secret_value()
        prefix = settings.prefix or self._name
        self._container = mcp._container
        self._store = Store
        mcp.singleton(Store, lambda: Store(url, prefix=prefix))
        mcp.singleton(Bus, lambda: Bus(url, prefix=prefix))

    async def start(self, section: BaseModel | None) -> None:
        from .store import _masked

        settings = cast("StoreSettings", section)
        url = settings.url.get_secret_value()
        logging.getLogger("kubed.mcp.store").info(
            "store: %s, prefix %s", _masked(url), settings.prefix or self._name
        )
        if _scheme(url) != "memory":
            # Entered here, so an unreachable server fails the boot.
            await self._container.resolve(self._store)


def _builtin_components(
    name: str,
) -> tuple[Component, Component, Component, Component]:
    """The built-in components of the server named ``name``, made for it alone."""
    return (
        _ServingComponent(),
        _TelemetryComponent(name),
        _DeliveryComponent(),
        _StoreComponent(name),
    )
