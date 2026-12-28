"""``QuickMCP``: a FastMCP server, built by a factory, with a container beside it.

It wraps FastMCP and never subclasses it: ``mcp.server`` is the FastMCP instance, public
for what this class does not cover.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import inspect
import logging
import os
import signal
import threading
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from typing import Any, Concatenate, ParamSpec, TypeVar, cast

import anyio.to_thread
from fastmcp import FastMCP
from fastmcp.server.auth import AuthProvider
from fastmcp.server.middleware import Middleware
from pydantic import BaseModel
from starlette.middleware import Middleware as RouteMiddleware
from starlette.routing import WebSocketRoute

from ._builtins import (
    DeliverySettings,
    ServerSettings,
    StoreSettings,
    _builtin_components,
)
from ._config import Config, ConfigError, LoadedConfig, Source, _Top, load_config
from ._connections import Connection, Connections
from ._handshake import _Describe, _instructions_for
from ._libraries import _LIBRARIES, Libraries
from ._seam import _SEAM_CALL, _open_the_seam, _ReadScopes
from ._show import _Show
from ._shutdown import _listen_ender, _Stop, _stop_hook
from ._tools import Words, _Words
from .client import Client, current
from .components import Component, _start_all, _stop_all, _what
from .container import (
    _CALL,
    SERVING,
    SESSION,
    SINGLETON,
    TRANSIENT,
    Container,
    Recipe,
    _Call,
)
from .delivery import (
    _RESOLVERS,
    BinaryPointer,
    DeliveryDefault,
    Instructions,
    _header_prefix,
    _Resolver,
    _ResolveScope,
)
from .entrypoints import Group, Implementations
from .gateway import _TakeThePrefix
from .health import HealthComponent
from .logs import LOGS, LoggingSettings, Logs
from .openapi import Param, Shape, _declare, _Routes
from .plugins import (
    AgentMeta,
    CommandReader,
    Plugin,
    PluginLoader,
    Plugins,
    PluginSet,
    Site,
    View,
    _PinScope,
)
from .resources import Library

T = TypeVar("T")
P = ParamSpec("P")
R = TypeVar("R")
F = TypeVar("F", bound=Callable[..., Any])
M = TypeVar("M", bound=BaseModel)
_ViewFn = TypeVar("_ViewFn", bound=Callable[[], "View | Awaitable[View]"])

# ``singleton``'s ``instance`` when none is given: ``None`` may be one.
_UNSET: Any = object()


class _CallScope(Middleware):
    """Opens the per-call slot transients are kept in, and exits what they entered."""

    def __init__(self, container: Container) -> None:
        self.container = container

    async def on_request(self, context: Any, call_next: Any) -> Any:
        # A resources/read's slot was opened at the seam (APP-19): it is shared, and
        # nothing nested in it shares it again. Its transients are torn down here,
        # inside FastMCP's Context and the call metrics, as every other call's are; the
        # seam's own exit then finds the stack empty.
        opened = _CALL.get()
        if (
            opened is not None
            and opened is _SEAM_CALL.get()
            and opened.container is self.container
        ):
            token = _SEAM_CALL.set(None)
            try:
                async with opened.stack:
                    return await call_next(context)
            finally:
                _SEAM_CALL.reset(token)
        call = _Call(self.container)
        token = _CALL.set(call)
        try:
            async with call.stack:
                return await call_next(context)
        finally:
            _CALL.reset(token)


def _signed_as(
    source: Callable[Concatenate[Any, P], R],
) -> Callable[[Callable[..., Any]], Callable[Concatenate[Any, P], R]]:
    """Gives a method that passes everything through to ``source`` its signature: for
    type checkers by its type, for ``inspect`` and ``help()`` by ``__wrapped__``, and
    its own docstring followed by ``source``'s."""

    def sign(fn: Callable[..., Any]) -> Callable[Concatenate[Any, P], R]:
        fn.__wrapped__ = source  # type: ignore[attr-defined]
        fn.__doc__ = "\n\n".join(
            inspect.cleandoc(doc) for doc in (fn.__doc__, source.__doc__) if doc
        )
        return fn

    return sign


_BOOT = logging.getLogger("kubed.mcp.config")

_AUTH_FIXED = (
    "auth is fixed once serving starts: set mcp.auth before run() or http_app()"
)
_SERVERS_FIXED = (
    "the OpenAPI servers are fixed once serving starts: "
    "call mcp.openapi_servers before run() or http_app()"
)


def _with_teardown(
    container: Container,
    lifespan: Callable[[FastMCP], AbstractAsyncContextManager[Any]] | None,
    *,
    parts: Sequence[tuple[Component, BaseModel | None]],
    boot_line: str,
    references_line: str | None = None,
    on_enter: Callable[[], None],
    on_started: Callable[[], None] = lambda: None,
    on_stopped: Callable[[], None] = lambda: None,
    check: Callable[[], list[str]] = list,
    on_checked: Callable[[], None] = lambda: None,
) -> Callable[[FastMCP], AbstractAsyncContextManager[Any]]:
    """The server's lifespan, with the components started before it and stopped after.

    On every entry: ``on_enter`` runs and the boot line is logged. ``check`` then reads
    each reference held until the start in a worker thread, and the error lines it
    gives fail the boot in one ``ConfigError`` before any component starts (CON-6);
    else the references line is logged when the config holds a reference (CFG-29),
    and ``on_checked`` runs. Then each component starts in order, the server's
    ``lifespan`` runs, the started components stop in reverse, and the container is
    torn down last. ``on_started`` runs once every start has returned, and
    ``on_stopped`` before the stops, also when the server's ``lifespan`` raised. A
    start that raises stops those already started, tears the container down and fails
    the boot with its error.
    """

    @asynccontextmanager
    async def run(server: FastMCP) -> AsyncIterator[Any]:
        try:
            on_enter()
            _BOOT.info("%s", boot_line)
            lines = await anyio.to_thread.run_sync(check)
            if lines:
                raise ConfigError(
                    "the config's references did not resolve:\n" + "\n".join(lines)
                )
            # After the check: until a connection answers it, a held reference may be
            # a password that starts with a scheme (CON-6).
            if references_line is not None:
                _BOOT.info("%s", references_line)
            on_checked()
            started = await _start_all(parts)
            on_started()
            try:
                if lifespan is None:
                    yield {}
                else:
                    async with lifespan(server) as state:
                        yield state
            finally:
                on_stopped()
                await _stop_all(started)
        finally:
            await container.aclose()

    return run


def _installed(distribution: str | None) -> str | None:
    """The installed version of ``distribution``; None when it is None or missing."""
    if distribution is None:
        return None
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version(distribution) or None
    except PackageNotFoundError:
        return None


def _refuse_serving_options(
    config: BaseModel,
    server: ServerSettings,
    logging_: LoggingSettings,
    http_options: Mapping[str, Any],
) -> None:
    """Refuse a serving setting passed to ``run()``: it is the config's to set.

    Given one, FastMCP would serve stdio with it unread, or take it twice. A
    ``uvicorn_config`` holding ``timeout_graceful_shutdown`` is refused the same way,
    as ``server.graceful_timeout`` sets it. The error names the first such key and
    where it is set: the field's own env var and flag, read from the loaded class, so
    a subclass's names are the ones shown.
    """
    for key in http_options:
        if key == "show_banner":
            raise TypeError("run() takes no 'show_banner': no banner is ever printed")
        if key == "transport":
            raise TypeError(f"run() takes no {key!r}: {_set_top(config, key)}")
        if key in ("host", "port"):
            raise TypeError(f"run() takes no {key!r}: {_set_it(server, 'server', key)}")
        if key == "log_level":
            raise TypeError(
                f"run() takes no {key!r}: {_set_it(logging_, 'logging', 'level')}"
            )
    uvicorn_config = http_options.get("uvicorn_config")
    if isinstance(uvicorn_config, Mapping):
        if "timeout_graceful_shutdown" in uvicorn_config:
            raise TypeError(
                "run() takes no uvicorn_config['timeout_graceful_shutdown']: "
                f"{_set_it(server, 'server', 'graceful_timeout')}"
            )
        for key in ("log_config", "log_level"):
            if key in uvicorn_config:
                raise TypeError(
                    f"run() takes no uvicorn_config[{key!r}]: "
                    f"{_set_it(logging_, 'logging', 'level')}"
                )


def _names(model: BaseModel, field: str) -> list[str]:
    """The env var and the flag of ``model``'s ``field``, those it has, read from its
    class."""
    extra = type(model).model_fields[field].json_schema_extra
    return [extra[k] for k in ("env", "arg") if isinstance(extra, dict) and k in extra]


def _set_it(section: BaseModel, key: str, field: str) -> str:
    """Where ``<key>.<field>`` is set: its env var and flag, a file key, a hook."""
    return (
        f"set {key}.{field} in the config "
        f"({', '.join([*_names(section, field), f'a {key}: file key'])}) or through "
        f"hooks={{{key!r}: ...}}"
    )


def _set_top(config: BaseModel, field: str) -> str:
    """Where the config's own item ``field`` is set: its env var and flag, a file key.

    No hook supplies it, so the text names none.
    """
    return (
        f"set {field} in the config "
        f"({', '.join([*_names(config, field), f'a {field}: file key'])})"
    )


class _Terminated(BaseException):
    """Raised by the SIGTERM handler ``run()`` installs, to unwind the serving."""


@contextmanager
def _sigterm_unwinds() -> Iterator[None]:
    """Make SIGTERM a clean stop for the length of the ``with``: ``run()`` returns.

    uvicorn finishes its graceful stop, puts the previous handler back and raises
    SIGTERM again, inside FastMCP's lifespan, where the components' stops are still
    to run. With the default handler that ends the process first. Ours raises here
    instead, so the stops run and the ``with`` ends. Only the default is replaced,
    and only on the main thread, where handlers can be set.
    """
    if (
        threading.current_thread() is not threading.main_thread()
        or signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL
    ):
        yield
        return

    def handler(signum: int, frame: Any) -> None:
        # Restore the default first: a second SIGTERM kills at once, not inside a stop.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        raise _Terminated

    signal.signal(signal.SIGTERM, handler)
    try:
        yield
    except _Terminated:
        pass
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)


class QuickMCP:
    """A FastMCP server and a container, built by a factory and run by ``run()``.

    ``header_prefix`` names the server's own headers: with ``"Kb"``, every ``X-MCP-*``
    input is also read as ``Kb-*``, which wins (DLV-16). An invalid ``header_prefix``
    raises ``ValueError``.

    ``distribution`` names the installed distribution the server describes itself from
    (its version, summary, license and repository); None describes none.
    ``mcp.distribution`` reads it back. The server's version is ``version=`` when
    given, else that distribution's, else ``0.0.0``: ``initialize``, ``/health`` and
    the OpenAPI document all name it.

    ``sections`` are the config classes the server takes, each stamped with ``@config``,
    beside the built-in ``server``, ``telemetry``, ``delivery``, ``logging``,
    ``redis`` and ``store`` sections every server has: a
    subclass under one of their keys replaces it. ``transport`` is the config's own
    item, at its top, which no section supplies. ``components`` are
    ``Component`` instances: each one's ``section`` is composed with them, each
    registers at the end of construction, after the built-in components (a
    ``HealthComponent`` among them takes the health built-in's place instead), and each
    starts when serving starts and stops when it ends (``Component``). ``config``
    gives their values in code: a mapping, a section instance, or an iterable of them.
    The config loads first thing in ``__init__`` (unless ``loaded`` gives it already
    loaded), so a bad one stops construction, and ``mcp.config`` is the loaded
    instance. Each section class resolves by ``Inject[...]``, and ``Inject[Config]`` is
    the whole config.

    ``argv`` is the server's flags, ``sys.argv[1:]`` from its entry point: None reads
    none, as quick-mcp never reads ``sys.argv``. ``environ`` is the env vars read, and
    ``os.environ`` when None. Neither goes with ``config``, which reads no file, env var
    or flag: passing either with it raises ``TypeError``. ``mcp.config_sources`` says
    where each item's value came from.

    ``hooks`` supplies a built-in's section from the server's own config, in place of
    that section's file entries, env vars and flags, none of which is then read. It maps
    ``"server"``, ``"telemetry"``, ``"delivery"``, ``"logging"``,
    ``"redis"`` or ``"store"`` to a callable: ``transport``, the config's
    own item, takes no hook. Once the config validates, with the
    hooked sections at their defaults (a hooked section's every field needs a default,
    since its own sources aren't read), each hook is called
    with it, in that order, and returns an instance of the class holding its key, the
    server's subclass when one replaces the built-in. That instance is validated, the
    config validated again with it in place, and its items' source is ``hook``. Any
    other key raises ``ValueError``, and a value that isn't callable, a ``hooks`` that
    isn't a mapping or a hook returning another type raises ``TypeError``. A hook that
    raises propagates as it is.

    ``loaded`` is a config ``load_config()`` loaded, and the server is built from it as
    it is: no source is read again, ``mcp.config_sources`` is its record, and its
    components register and start as ``components=`` do. Passing it with ``sections``,
    ``components``, ``hooks``, ``config``, ``argv`` or ``environ`` raises ``TypeError``,
    as does a ``loaded`` that isn't a ``LoadedConfig``. A ``LoadedConfig`` builds one
    server, so a second ``QuickMCP`` given the same one raises ``TypeError``.
    """

    def __init__(
        self,
        name: str,
        *,
        loaded: LoadedConfig | None = None,
        sections: Iterable[type[BaseModel]] | None = None,
        components: Iterable[Component] | None = None,
        hooks: Mapping[str, Callable[[Config], BaseModel]] | None = None,
        config: Mapping[str, Any] | BaseModel | Iterable[BaseModel] | None = None,
        argv: Sequence[str] | None = None,
        environ: Mapping[str, str] | None = None,
        header_prefix: str | None = None,
        distribution: str | None = None,
        **fastmcp_options: Any,
    ):
        if loaded is not None:
            if not isinstance(loaded, LoadedConfig):
                raise TypeError(
                    f"loaded= takes what load_config() returns, got {_what(loaded)}"
                )
            given = [
                f"{key}="
                for key, value in (
                    ("sections", sections),
                    ("components", components),
                    ("hooks", hooks),
                    ("config", config),
                    ("argv", argv),
                    ("environ", environ),
                )
                if value is not None
            ]
            if given:
                raise TypeError(
                    "loaded= is already loaded: pass "
                    f"{', '.join(given)} to load_config() (or to Cli(...)), "
                    "not with loaded="
                )
        else:
            loaded = load_config(
                sections=() if sections is None else sections,
                components=() if components is None else components,
                hooks=hooks,
                config=config,
                argv=argv,
                environ=environ,
            )
        checked = loaded._components
        loaded_config = loaded._loaded
        header_prefix = _header_prefix(header_prefix)
        self._serving = False
        # Whether the HTTP app was ever built: a lifespan entered before it is stdio,
        # FastMCP's in-memory client included.
        self._over_http = False
        self._openapi_servers: list[dict[str, Any]] = []
        self._distribution = distribution
        self._schema = loaded_config.schema
        # One version for initialize, /health and the document, never FastMCP's own.
        if not fastmcp_options.get("version"):
            fastmcp_options["version"] = _installed(distribution) or "0.0.0"
        # Before the components register, so a route they declare is recorded.
        self._routes = _Routes()
        self._container = Container()
        self._groups: dict[type, Group] = {}
        self._config = loaded_config.config
        self._config_sources = loaded_config.sources
        self._references = loaded_config.references
        self._provided = loaded_config.provided
        health = next((c for c in checked if isinstance(c, HealthComponent)), None)
        parts = [
            (
                c,
                None
                if c.section is None
                else cast(BaseModel, loaded_config.provided[c.section]),
            )
            for c in (
                *_builtin_components(name, health),
                *(c for c in checked if not isinstance(c, HealthComponent)),
            )
        ]
        # Before the components register: the probes read them.
        self._parts = parts
        # The lifespan entries whose every start has returned and haven't begun to stop.
        self._live = 0
        lifespan = fastmcp_options.pop("lifespan", None)
        if "client_log_level" in fastmcp_options:
            raise TypeError(
                "QuickMCP takes no 'client_log_level': "
                + _set_it(
                    cast(BaseModel, loaded_config.provided[LoggingSettings]),
                    "logging",
                    "client_level",
                )
            )
        self.server = FastMCP(
            name,
            client_log_level=cast(
                LoggingSettings, loaded_config.provided[LoggingSettings]
            ).client_level,
            lifespan=_with_teardown(
                self._container,
                lifespan,
                parts=parts,
                boot_line=loaded_config.boot_line,
                references_line=loaded_config.references.line,
                on_enter=self._serving_starts,
                on_started=self._started,
                on_stopped=self._stopped,
                check=loaded_config.references.check,
                on_checked=lambda: self._connections._fix(),
            ),
            **fastmcp_options,
        )
        # _CallScope is outermost but for the call metrics, so every other middleware
        # and handler shares one call's slot (APP-6). The telemetry component puts the
        # metrics in at registration, below.
        self.server.middleware.insert(0, _CallScope(self._container))
        SERVING[self.server] = self._container
        for key, value in loaded_config.provided.items():
            self._container.provide(key, value)
        # Before the components register, so one may add a connection (CON-3), and
        # bound to the load's resolver, so a held reference reads through it (CON-6).
        self._connections = Connections(loaded_config.resolver, self._container)
        loaded_config.resolver.connections = self._connections
        self._container.provide(Connections, self._connections)
        # FastMCP's own, unchanged.
        self.prompt = self.server.prompt
        self.add_middleware = self.server.add_middleware
        self.add_provider = self.server.add_provider
        self.add_extension = self.server.add_extension
        self.add_transform = self.server.add_transform
        self.custom_route = self.server.custom_route
        # The tool as registered, not as a caller is shown it: see the docstring of
        # QuickMCP.get_tool.
        self.get_tool = self.server.get_tool
        self._plugins = Plugins(self.server, self._container)
        # The server's stop (APP-15): the listen-ender, the reads that wait and the
        # server's own routes (mcp.stopping, APP-20) share it.
        self._stop = _Stop()
        self._libraries = Libraries(
            self.server,
            self._container,
            self._plugins,
            self.server.name,
            stop=self._stop,
        )
        _LIBRARIES[self.server] = self._libraries
        # The inputs resolve once per request, inside _CallScope and outside the pin, so
        # the build key's prefix is the one this request resolved.
        self._resolver = _Resolver(
            header_prefix, cast(DeliverySettings, self._provided[DeliverySettings])
        )
        _RESOLVERS[self.server] = self._resolver
        self.transient(Client, current)
        self.server.middleware.insert(1, _ResolveScope(self._resolver))
        # Inside the resolution, outside everything that reads plugins.
        self.server.middleware.insert(2, _PinScope(self._plugins))
        # Inside the pin, so the prefix it takes off is the one the pinned build
        # writes; outside ReadTheIndex and every provider, so none sees a prefix.
        self.server.middleware.insert(3, _TakeThePrefix())
        # Outside every middleware the server adds, so it adds back what any filter
        # took out of tools/list (DLV-22).
        self.server.middleware.insert(4, _Show(self.server))
        # The same four, for a resources/read alone, before FastMCP looks its address
        # up: the component scopes above share what they find open (APP-19).
        _open_the_seam(
            self.server,
            _ReadScopes(self._container, self._resolver, self._plugins, self.server),
        )
        # Inside the resolution, so the handshake echoes and is written for this
        # request's; appended, as no other middleware needs to see it first.
        self._instructions: Instructions | None = None
        self.add_middleware(_Describe(lambda: self._instructions, self._plugins))
        self._plugins.set_instructions(
            lambda resolved: _instructions_for(
                self._instructions, self.server.instructions, resolved
            )
        )
        # Installed libraries import here, so a broken one stops construction with the
        # config still unclaimed.
        self._libraries.load_installed()
        # Claimed only once every argument has passed: from here on a component may
        # have registered, so the load stays claimed.
        loaded._claim()
        # Last, so a component's middleware goes in after the scopes above are placed
        # by their index: the built-ins first, then the server's, in order.
        for component, section in parts:
            component.register(self, section)
        # FastMCP reads auth when it builds the HTTP app, and its own HTTP run builds
        # it through this method: from then on auth is fixed. The instance's method is
        # wrapped, so QuickMCP still never subclasses FastMCP (APP-2).
        build = self.server.http_app

        @functools.wraps(build)
        def http_app(*args: Any, **kwargs: Any) -> Any:
            self._serving_starts()
            self._over_http = True
            return build(*args, **kwargs)

        self.server.http_app = http_app  # type: ignore[method-assign]

    @property
    def distribution(self) -> str | None:
        """The installed distribution the server describes itself from, or None."""
        return self._distribution

    def route(
        self,
        method: str | Sequence[str],
        path: str,
        *,
        body: Shape | None = None,
        body_required: bool = True,
        response: Shape | None = None,
        responses: Mapping[int, tuple[str, Shape | None]] | None = None,
        errors: Mapping[int, str] | None = None,
        parameters: Sequence[Param] = (),
        media_type: str = "application/json",
        tags: Sequence[str] = (),
        public: bool = False,
        include_in_schema: bool = True,
        mcp_tool: str | None = None,
        mcp_resource: str | None = None,
    ) -> Callable[[F], F]:
        """Serves a handler at ``path`` as ``custom_route`` does, and records it.

        ``method`` is one HTTP method or a list, upper-cased. One that isn't GET, POST,
        PUT, PATCH, DELETE or OPTIONS raises ``ValueError``, as does a method and path
        declared twice (within one call too) or no method at all. ``body`` and
        ``response`` are a pydantic type, a JSON schema dict or ``tool(name)``;
        ``responses`` maps a status to ``(description, shape)`` and ``errors`` a status
        to its description. ``parameters`` are the query and header ``Param`` s beside
        the path's own: an ``in_`` that isn't query or header, a name repeated within
        one ``in_`` or one that is also a path parameter raises ``ValueError``.
        ``body_required=False`` describes an optional body, which the handler reads
        empty as it chooses. ``media_type`` is the body's. The decorator returns the
        handler.
        """

        def decorator(fn: F) -> F:
            return _declare(
                self,
                method,
                path,
                fn,
                body=body,
                body_required=body_required,
                response=response,
                responses={} if responses is None else dict(responses),
                errors={} if errors is None else dict(errors),
                parameters=tuple(parameters),
                media_type=media_type,
                tags=tuple(tags),
                public=public,
                include_in_schema=include_in_schema,
                mcp_tool=mcp_tool,
                mcp_resource=mcp_resource,
            )

        return decorator

    def schema(self, model: type[M]) -> type[M]:
        """Records a pydantic model as a component of the schema, and returns it."""
        self._routes.schema(model)
        return model

    def openapi_servers(self, servers: Sequence[Mapping[str, Any]]) -> None:
        """Gives the OpenAPI document its ``servers``, for a server under a path.

        ``servers`` is a list of OpenAPI server objects, each with a ``url``, such as
        ``[{"url": "/api"}]``. They are copied, and a second call replaces the first
        (``[]`` leaves ``servers`` out again). Call it before serving starts
        (``run()``, ``http_app()`` or the lifespan), or it raises ``RuntimeError``.
        Anything but a list of mappings is a ``TypeError``, and an item without a
        string ``url`` is a ``ValueError``.
        """
        if isinstance(servers, str | bytes) or not isinstance(servers, Sequence):
            raise TypeError(
                "openapi_servers takes a list of server objects, such as "
                f"[{{'url': '/api'}}], got {_what(servers)}"
            )
        for index, item in enumerate(servers):
            if not isinstance(item, Mapping):
                raise TypeError(
                    "openapi_servers takes a list of server objects: "
                    f"item {index} is {_what(item)}"
                )
        for index, item in enumerate(servers):
            if not isinstance(item.get("url"), str):
                raise ValueError(f"openapi_servers: item {index} has no 'url'")
        if self._serving:
            raise RuntimeError(_SERVERS_FIXED)
        self._openapi_servers = copy.deepcopy([dict(s) for s in servers])
        self._routes.version += 1

    def _started(self) -> None:
        self._live += 1

    def _stopped(self) -> None:
        self._live -= 1

    def _serving_starts(self) -> None:
        """Serving has started: ``run()`` was called, the HTTP app built
        (``mcp.server.http_app()``), or the lifespan entered."""
        self._serving = True

    @property
    def auth(self) -> AuthProvider | None:
        """The server's auth provider, ``mcp.server.auth``: None serves without auth.

        Set it before serving starts, from the server's build code or a component's
        ``register``: FastMCP reads it when it builds the HTTP app. Once ``run()`` is
        called, the HTTP app built (``mcp.server.http_app()``) or the lifespan
        entered, setting it raises ``RuntimeError``.
        """
        return self.server.auth

    @auth.setter
    def auth(self, provider: AuthProvider | None) -> None:
        if self._serving:
            raise RuntimeError(_AUTH_FIXED)
        self.server.auth = provider

    @property
    def logs(self) -> Logs:
        """The process's logging, ``kubed.mcp.Logs``: every server shares it."""
        return LOGS

    @property
    def config(self) -> Config:
        """The config loaded at construction: read-only, and never reloaded."""
        return self._config

    @property
    def config_sources(self) -> Mapping[str, Source]:
        """Where each leaf item's value came from, by its dotted path, in item order:
        read-only, as ``config`` is."""
        return self._config_sources

    @property
    def config_references(self) -> Mapping[str, str]:
        """Each reference in the config as written, by its path below its item, in
        item order: read-only, and empty when the config holds none (CFG-29)."""
        return self._references.record

    @property
    def store_prefix(self) -> str:
        """The base prefix of every key and channel the server's store writes:
        ``store.prefix``, else the server's name. Read-only."""
        return cast(StoreSettings, self._provided[StoreSettings]).prefix or (
            self.server.name
        )

    @property
    def stopping(self) -> asyncio.Event:
        """Set when the server begins to stop on HTTP, at the signal that ends listen
        streams and answers waiting reads, before uvicorn drains (APP-20): a server's
        own long poll waits on it beside its own wait. Read in the server's loop: with
        none running it raises ``RuntimeError``. Each ``run()`` starts it unset."""
        return self._stop.event()

    @_signed_as(FastMCP.resource)
    def resource(self, uri: Any, *args: Any, **kwargs: Any) -> Any:
        """FastMCP's ``resource``, with its signature, given what it is given (APP-4),
        except that once the server has a plugin a URI or template under
        ``prompt://``, ``agent://`` or ``rule://`` is refused with a ``ValueError``:
        those are the plugins' (PLUG-72); so is one under a scheme a library serves
        (RES-5). FastMCP's own documentation follows."""
        self._plugins.check_own(uri)
        self._libraries.check_own(uri)
        return self.server.resource(uri, *args, **kwargs)

    @_signed_as(FastMCP.tool)
    def tool(self, name_or_fn: Any = None, *args: Any, **kwargs: Any) -> Any:
        """FastMCP's ``tool``, with its signature, given what it is given (APP-4),
        except that once the server has a plugin or a library a tool named
        ``list_resources`` or ``read_resource`` is refused with a ``ValueError``: the
        plugin layer serves both itself (DLV-7). FastMCP's own documentation follows."""
        name = kwargs.get("name")
        if name is None:
            if isinstance(name_or_fn, str):
                name = name_or_fn
            elif inspect.isroutine(name_or_fn):
                name = name_or_fn.__name__
        if name is not None or name_or_fn is not None:
            self._plugins.check_own_tool(name)
            return self.server.tool(name_or_fn, *args, **kwargs)
        # @mcp.tool(), named by the function it is given.
        decorator = self.server.tool(name_or_fn, *args, **kwargs)

        def register(fn: Any) -> Any:
            self._plugins.check_own_tool(getattr(fn, "__name__", None))
            return decorator(fn)

        return register

    def websocket_route(
        self,
        path: str,
        endpoint: Callable[..., Any],
        *,
        name: str | None = None,
        public: bool = False,
    ) -> None:
        """Serves a WebSocket at ``path`` on the HTTP app, beside the custom routes.

        ``endpoint`` is a Starlette WebSocket endpoint: ``async def f(websocket)``.
        ``path`` is used as given, as ``custom_route`` does, so a server that mounts
        under a prefix puts the prefix in it. Nothing is served on stdio. Sign-in
        checks its handshake unless ``public`` is True (AUTH-16), and ``principal()``
        in the endpoint is its caller.
        """
        from . import _signin  # imported where it is used, as auth and openapi do

        # FastMCP's ``custom_route`` makes only HTTP routes and it has no public way
        # to add a WebSocket one, though its app serves whatever Route is in this list.
        # This is the one place quick-mcp touches the private list.
        self.server._additional_http_routes.append(
            WebSocketRoute(
                path,
                endpoint,
                name=name,
                middleware=[
                    RouteMiddleware(_signin.Handshake, mcp=self, public=public)
                ],
            )
        )

    def add_plugin(
        self,
        address: str | os.PathLike[str],
        *,
        namespace: str | None = None,
        manifest: Mapping[str, object] | None = None,
    ) -> Plugin:
        """Serves the plugin at ``address``: its skills, its commands and its agents.

        A bare path or a ``file://`` URL is read in place; any other scheme needs a
        loader registered with ``add_loader``. ``namespace`` None is the server's name,
        so a skill at ``skills/<name>/`` is ``skill://<server>/<name>/SKILL.md``; given
        ``"x"``, it is ``skill://x/<name>/SKILL.md``. An empty namespace is refused with
        a ``ValueError``: there is no root. Plugins under one namespace merge. A plugin
        that does not load, or that would serve something already served, is refused
        with a ``PluginError`` naming the reason, and nothing of it is served.

        ``manifest`` is the plugin's marketplace entry, merged with its ``plugin.json``
        as Claude Code merges them (``read_plugin``).
        """
        return self._plugins.add(address, namespace, manifest)

    def serve_bundles(
        self,
        path: str = "/plugins",
        *,
        owner: Mapping[str, str] | None = None,
        extra_files: Callable[[Plugin, View], Iterable[tuple[str, str]]] | None = None,
        public: bool = False,
    ) -> None:
        """Serves each plugin a request is served as an archive Claude Code installs,
        at ``GET <path>/<library>/<plugin>.zip``, and each library of them as a
        marketplace, at ``GET <path>/<library>/.claude-plugin/marketplace.json``
        (BND-2).

        ``owner`` is the ``owner`` of every marketplace, in place of
        ``{"name": <the server's name>}``; one with no ``name`` is a ``ValueError``.
        ``path`` starts with ``/``, else it is a ``ValueError``; one trailing ``/`` is
        dropped. The routes are checked as any ``route`` is unless ``public`` is True
        (BND-17).

        ``extra_files(plugin, view)`` names files to add to a plugin's archive, as
        ``(archive_path, served_uri)`` pairs: each holds what MCP serves the request at
        ``served_uri``. It is a plain function, run on the event loop, so it must not
        block, and it is called once per build and plugin, so the view's key decides
        what it names and what that reads. A path an archive may not hold, and an
        address the request is not served, are left out with a warning; a read that
        fails, or a function that raises, fails the plugin's archive (BND-6).
        """
        from . import _bundles  # imported where it is used, as auth and openapi do

        if not path.startswith("/"):
            raise ValueError(f"serve_bundles: path '{path}' does not start with '/'")
        if owner is not None and not owner.get("name"):
            # Claude Code refuses a marketplace without one, for everyone.
            raise ValueError("serve_bundles: owner has no 'name'")
        owner = None if owner is None else dict(owner)
        _bundles.serve(self, path.removesuffix("/"), public, owner, extra_files)

    def add_library(self, library: Library) -> Library:
        """Adds ``library``, an instance of a ``Library`` subclass, and returns it.

        A class is a ``TypeError``: an installed class is registered by an entry point.
        A library without a scheme, with a scheme that is not a lowercase RFC 3986 one
        without ``+``, with a plugin's (``skill``, ``prompt``, ``agent``, ``rule``) or
        MCP Apps' (``ui``), with one another library has, or whose scheme the server
        has a resource of its own under, is refused with a ``LibraryError`` (a
        ``ValueError``), and nothing of it is kept (RES-4). Once added, ``resource``
        refuses its scheme (RES-5). The container gives the instance back as
        ``await mcp.resolve(type(library))``.
        """
        return self._libraries.add(library)

    def plugin_set(self) -> PluginSet:
        """A new, empty set of plugins, not served until ``serve(set)`` (PLUG-50).

        ``set.add(address, ...)`` reads a plugin as ``add_plugin`` does, and
        ``set.keep(plugin)`` carries one served now, unread.
        """
        return self._plugins.plugin_set()

    def serve(self, staging: PluginSet) -> None:
        """Serves ``staging`` whole, in place of what is served, and moves
        ``generation`` on by one (PLUG-51).

        A plugin left out of the set is no longer served. A set made by another
        server is refused with a ``ValueError``, and a server's first plugins, when it
        has its own resource under ``prompt://``, ``agent://`` or ``rule://``, with a
        ``PluginError`` (PLUG-72).
        """
        self._plugins.serve(staging)

    @property
    def generation(self) -> int:
        """How many sets this server has served: 0 until a set is first served."""
        return self._plugins.generation

    def plugin_view(self, fn: _ViewFn) -> _ViewFn:
        """Sets the server's view, and returns ``fn``, so it works as a decorator
        (PLUG-53).

        ``fn()`` runs once per MCP request, inside it, so it can read the request
        (``request_values()``). Its ``View`` says which plugins the request is served:
        one it does not admit is absent for that request. ``admits`` runs only when a
        build is made, once per generation and view key, so the key must decide what
        it admits.

        ``fn`` may be a coroutine function: its result is awaited inside the request,
        and a set it serves with ``serve()``, after any await, is the one that request
        reads. A synchronous ``fn`` runs on the event loop and must not block: I/O
        goes in an async view. A ``fn()`` that raises fails the request with ``-32603``
        "Internal server error", and one that raises an ``MCPError`` fails it with
        that error.
        """
        self._plugins.set_view(fn)
        return fn

    def add_rewriter(self, fn: Callable[[Site, str], str]) -> None:
        """Adds ``fn`` to the server's rewriters, run in the order added (PLUG-56).

        ``fn(site, text)`` returns the text to serve in place of ``text``: each text
        file a plugin serves, a skill's, a command's or an agent's, and each skill
        folder's ``_index.md`` and ``_index.json``. ``site`` says where the file is and
        who it is served to (``Site``). It runs when a build is made, once per
        generation and view key, never on a read, so a skill's digests match what is
        served. A rewriter that raises, returns anything but a ``str``, or leaves a
        file that no longer reads as what it was under its name fails that item for
        that view alone, logged at error (PLUG-59). It takes effect from the next
        request.
        """
        self._plugins.add_rewriter(fn)

    def command_reader(self, fn: CommandReader) -> CommandReader:
        """Reads the commands of every plugin read from now on with ``fn``, and returns
        ``fn``, so it works as a decorator (PLUG-62).

        ``fn(text, path, name, plugin)`` is given the command file's text as served,
        its ``path`` from the plugin root, ``/``-separated, the ``name`` it is served
        under and the ``Plugin`` it is in, and returns a FastMCP ``Prompt`` to serve, or
        a string: the reason the command is skipped. It runs once when the plugin is
        read, where a string, a raise or any other result skips the command with the
        warning ``prompt <path> is skipped: <reason>``; and again in each build whose
        text for the command differs from the text read (a rewriter's, PLUG-56), where
        a skip fails the prompt for that build alone. With no rewriter, or text a build
        leaves unchanged, the first ``Prompt`` is served.

        A plugin is read and built by the reader set when it was read, and no build
        reads the disk. A ``Prompt`` named otherwise is served under the layer's name,
        and the name, namespace, clash and gateway prefix rules apply to it as to any
        command. The default reader is ``kubed.mcp.prompts.read_command``.
        """
        self._plugins.set_command_reader(fn)
        return fn

    def agent_meta(self, fn: AgentMeta) -> AgentMeta:
        """Adds ``fn``'s keys to each agent's ``agents/get`` ``_meta``, beside the
        layer's ``io.kubed/agent``, and returns ``fn``, so it works as a decorator
        (PLUG-73). A second call replaces the first.

        ``fn(name, plugin)`` runs once per agent when its plugin enters a set, after
        the agent's name is decided (PLUG-64), with that name and the ``Plugin`` as it
        enters, and never on a read; so it runs again on every set entry, each
        ``add_plugin`` included, and must be pure. It returns a dict, or None for
        nothing to add, and its JSON round trip is what is served. A returned
        ``io.kubed/agent`` key is dropped with a warning, as is a result that is not a
        dict or does not survive a trip through JSON. An ``fn`` that raises leaves
        that agent unserved in that set, logged at error and in the plugin's
        ``skipped`` as ``agent_meta failed: <reason>``. The ``agents/list`` card is
        unchanged.
        """
        self._plugins.set_agent_meta(fn)
        return fn

    def binary_pointer(self, fn: BinaryPointer) -> BinaryPointer:
        """Sets where ``read_resource`` says a binary's link is listed, and returns
        ``fn``, so it works as a decorator (DLV-6). A second call replaces the first.

        ``fn(uri)``, called with ``uri`` as the client sent it, returns where the
        blob's link is listed, or None. Its string follows, after a space, the
        sentence ``Not returned: binary content is not text.`` in the description
        ``read_resource`` gives of a blob that is neither an image nor text. An ``fn``
        that raises, or returns anything but a string, is logged at error and gives
        none.
        """
        self._plugins.set_binary_pointer(fn)
        return fn

    def delivery_default(self, fn: DeliveryDefault) -> DeliveryDefault:
        """Sets a per-client default for the delivery inputs, and returns ``fn``, so it
        works as a decorator (DLV-14). A second call replaces the first.

        ``fn(client_info)`` is called once each time a request's inputs are resolved,
        with the client's ``clientInfo``, an ``mcp_types.Implementation``, or None when
        the request names none: on ``initialize`` its ``params.clientInfo``, on any
        other request its ``_meta["io.modelcontextprotocol/clientInfo"]`` first, then
        the session's ``initialize``. A lookup that fails, or a ``clientInfo`` that is
        not one, counts as none. ``fn`` returns a partial ``Delivery``, None for any
        input it leaves alone, or None for all of them. Its answer beats the config's
        ``delivery`` and kubed-mcp's table of known clients, and a value its input does
        not take, or of a type ``Delivery`` does not allow it, falls through with one
        warning naming ``delivery_default <attribute>``. An ``fn`` that raises, or
        answers with anything but a partial ``Delivery`` or None, is logged at error
        and gives nothing.
        """
        self._resolver.default = fn
        return fn

    def add_client(
        self,
        name: str,
        *,
        client_info: Sequence[str] = (),
        user_agent: Sequence[str] = (),
    ) -> None:
        """Names a client this server knows, so it resolves to ``name`` (CLT-9).

        ``client_info`` are prefixes of the ``clientInfo`` name it sends, matched
        case-sensitively; ``user_agent`` are products of its ``User-Agent``, matched
        whole and case-insensitively. A row added here beats the built-in ones, the
        ``node`` and ``Google`` guesses included, when it matches as long or
        longer, and of two added rows the later wins a tie. A ``name`` that is not a
        token, or an entry that is not a non-empty string, is a ``ValueError`` and
        adds nothing.
        """
        self._resolver.clients.add(name, client_info=client_info, user_agent=user_agent)

    def ignore_client(self, *names: str) -> None:
        """Skips a gateway's own ``clientInfo`` names, so the client behind it is
        found (CLT-6, CLT-9). Each is a case-insensitive prefix, added to the built-in
        ``agentgateway``. A blank or non-string name is a ``ValueError`` and adds
        nothing.
        """
        self._resolver.clients.ignore(*names)

    def instructions(self, fn: Instructions) -> Instructions:
        """Sets the server's instructions, and returns ``fn``, so it works as a
        decorator (DLV-11). A second call replaces the first.

        ``fn(delivery)`` is called once per ``initialize`` and once per
        ``server/discover``, and wherever ``read_resource``'s description carries the
        instructions for a client that shows its model none (DLV-26), with a
        ``kubed.mcp.delivery.Resolved``: what the request
        resolved, its ``resources``, ``listed``, ``via``, gateway ``prefix`` and the
        ``extensions`` the client declares. Its string is the result's
        ``instructions``, written with the prefix as served text is. None, a raise or
        anything but a string gives the ``instructions`` the server was built with, and
        the last two are logged at error.
        """
        self._instructions = fn
        return fn

    def describe_resource_tools(
        self, *, list_resources: Words = None, read_resource: Words = None
    ) -> None:
        """Sets what ``list_resources`` and ``read_resource`` say they are for in this
        server (DLV-25). A second call replaces the first whole: an argument it leaves
        out goes back to kubed-mcp's words.

        Each argument is a string, or ``fn(delivery)``, given the request's
        ``kubed.mcp.delivery.Resolved``, which returns a string or None. ``fn`` is
        called each time the server gives the tool out: in a listing, and when a call
        or a generated page finds it by name. None or an empty string, as the argument
        or from ``fn``, keeps kubed-mcp's words for that request, and so does an ``fn``
        that raises or returns anything but a string, logged at error. The words'
        addresses are written with the request's gateway prefix. Any other value is a
        ``ValueError``, and nothing changes.
        """
        for name, value in (
            ("list_resources", list_resources),
            ("read_resource", read_resource),
        ):
            if value is not None and not isinstance(value, str) and not callable(value):
                raise ValueError(
                    f"{name} must be a string, a function of the delivery or None, "
                    f"not {type(value).__name__}"
                )
        self._plugins.set_tool_words(_Words(list_resources, read_resource))

    def add_connection(
        self, prefix: str, *, settings: Any, provider: str | None = None
    ) -> Connection:
        """Registers a connection under ``prefix``, with ``settings`` and, for one that
        answers values, the name of a provider in ``providers.mcp.kubed.io``, and
        returns it (CON-2, CON-3).

        A prefix with no scheme and ``://``, one that doesn't end in ``/``, one under
        ``env://`` or ``file://``, one already registered, or a provider the group
        doesn't hold, is refused with a ``ValueError``, and nothing is registered.
        """
        return self._connections._add(prefix, settings, provider)

    @property
    def connections(self) -> Connections:
        """The server's connections, which ``Inject[Connections]`` gives too (CON-4)."""
        return self._connections

    def add_loader(self, loader: PluginLoader) -> None:
        """Registers ``loader`` for the address schemes it names.

        ``LocalLoader`` is registered for ``file`` until the server adds its own, which
        replaces it. Any other scheme that already has a loader, or a second loader for
        ``file``, is refused with a ``ValueError``, and nothing is registered.
        """
        self._plugins.add_loader(loader)

    @property
    def plugins(self) -> tuple[Plugin, ...]:
        """The plugins of the served set, in the order they were added to it."""
        return self._plugins.served

    @property
    def libraries(self) -> tuple[type[Library], ...]:
        """The classes of the server's resource libraries, in the order added."""
        return self._libraries.classes

    def singleton(
        self,
        key: type[T],
        factory: Callable[..., Any] | None = None,
        *,
        instance: T = _UNSET,
    ) -> None:
        """Built once, on first use, and kept until the server shuts down.

        Given an ``instance``, built already, that is what ``key`` resolves to: the
        container never builds it, enters it or tears it down, as its caller owns it.
        """
        if instance is _UNSET:
            self._container.register(key, Recipe(factory or key, SINGLETON))
        elif factory is not None:
            raise TypeError("singleton() takes a factory or an instance, not both")
        else:
            self._container.provide(key, instance)

    def session(
        self,
        key: type[T],
        factory: Callable[..., Any] | None = None,
        *,
        by: type,
        ttl: float,
    ) -> None:
        """Built once per value of ``by``, kept until idle ``ttl`` seconds or ended."""
        self._container.register(key, Recipe(factory or key, SESSION, by=by, ttl=ttl))

    def transient(
        self, key: type[T], factory: Callable[..., Any] | None = None
    ) -> None:
        """Built once per call, and shared by everything in the call that asks."""
        self._container.register(key, Recipe(factory or key, TRANSIENT))

    def add_group(self, group: Group) -> None:
        """Injects ``Implementations[group.base]``, with the group's lifetime.

        The group needs a ``base``, and a base takes one group. Add it before serving
        starts.
        """
        if group.base is None:
            raise TypeError(f"{group.name} has no base: add_group needs one to key on")
        if self._serving:
            raise RuntimeError(
                "groups are fixed before serving starts: call add_group earlier"
            )
        if (other := self._groups.get(group.base)) is not None:
            raise ValueError(
                f"{other.name} already implements {group.base.__name__}; "
                f"{group.name} cannot be added for it"
            )
        lifetime = SINGLETON if group.lifetime == "singleton" else TRANSIENT
        self._container.register(
            Implementations[group.base],
            Recipe(lambda: Implementations(group, self._container), lifetime),
        )
        self._groups[group.base] = group

    def override(self, key: type[T], value: T) -> None:
        """What ``key`` resolves to from now on, whatever its recipe: for tests."""
        self._container.overrides[key] = value

    async def resolve(self, key: type[T]) -> T:
        """``key`` for code the server runs outside an MCP call.

        It is for the edges: a custom route's handler, a component's ``start``, a
        worker's entry point. Tools and factories take ``Inject[T]`` instead. Outside a
        call only what lives until shutdown resolves: a singleton, an instance, an
        override or a config section. Inside a call it shares the call's transients.

        A ``Store`` resolved before ``run()`` or on another loop is bound to no loop:
        it asks its engine for the running loop's client on each operation. On the
        ``memory`` engine each event loop has its own records, so what a loop wrote is
        gone with that loop. A task spawned inside a tool inherits the call, so
        ``resolve`` there sees that call's transients: spawn work through Docket, or
        resolve singletons only.
        """
        call = _CALL.get()
        if call is None or call.container is not self._container:
            return cast(T, await self._container.resolve_outside_call(key))
        return cast(T, await self._container.resolve(key))

    async def end_session(self, value: Any) -> None:
        """Ends every session built for ``value``, in reverse creation order."""
        await self._container.end_session(value)

    def run(self, **http_options: Any) -> None:
        """Serves until the process stops, on the config's ``transport``, with the
        ``server`` section off stdio.

        Its ``transport``, ``host`` and ``port`` come from the loaded config, so from
        ``config=``, or the file, env vars and flags the server was built with. Its
        ``logging`` section is set up as ``Logs`` does: root's level, and
        the stderr handler and format only when root has no handler.

        ``http_options`` go to FastMCP's HTTP transport (``path``, ``middleware``,
        ``uvicorn_config``) and are not used on stdio. On HTTP, ``uvicorn_config``
        gets ``timeout_graceful_shutdown`` from ``server.graceful_timeout`` and
        ``log_config`` None, so uvicorn's lines take the server's handler, and
        ``middleware`` gets the listen-ender first, ahead of the caller's: when the
        server begins to stop, open ``subscriptions/listen`` streams end cleanly
        while other requests get the timeout to finish. The log level is never
        passed on: given one, FastMCP's run puts its own handlers back on its logger
        and stops it propagating, for the life of the process.

        Serving starts here, so ``mcp.auth`` is fixed from this call on.

        Raises:
            TypeError: ``http_options`` holds a serving setting, ``transport``,
                ``host``, ``port``, ``log_level`` or ``show_banner``, or a
                ``uvicorn_config`` holding ``timeout_graceful_shutdown``,
                ``log_config`` or ``log_level``: those are
                the config's, and nothing runs.
        """
        server = cast(ServerSettings, self._provided[ServerSettings])
        logs = cast(LoggingSettings, self._provided[LoggingSettings])
        _refuse_serving_options(self._config, server, logs, http_options)
        self._serving_starts()
        if not LOGS._full:  # the Cli's setup, when there was one, stands
            LOGS._setup(logs, replace_root=False)
        with _sigterm_unwinds():
            self._serve(cast(_Top, self._config).transport, server, http_options)

    def _serve(
        self, transport: str, server: ServerSettings, http_options: dict[str, Any]
    ) -> None:
        self._stop.reset()  # each run starts unstopped
        if transport == "stdio":
            self.server.run(transport="stdio", show_banner=False)
            return
        with _stop_hook(self._stop) as stop:
            self.server.run(
                transport=transport,
                host=server.host,
                port=server.port,
                show_banner=False,
                **{
                    **http_options,
                    "uvicorn_config": {
                        **(http_options.get("uvicorn_config") or {}),
                        "timeout_graceful_shutdown": server.graceful_timeout,
                        # the one handler on root writes uvicorn's lines too
                        "log_config": None,
                    },
                    "middleware": [
                        _listen_ender(stop),
                        *(http_options.get("middleware") or []),
                    ],
                },
            )
