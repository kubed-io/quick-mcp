"""Background tasks beside the store: ``TasksComponent`` runs FastMCP's extension.

The protocol, the ``tasks/*`` methods and the worker are FastMCP's; this module only
gives the extension its arguments from the ``tasks`` section. It imports no
``fastmcp_tasks`` or ``docket`` at module level: the extension class is made when a
``TasksComponent`` is, and needs ``kubed-mcp[tasks]``.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import logging
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import Middleware
from pydantic import BaseModel, SecretStr, field_validator

from mcp.shared.exceptions import MCPError

from ._builtins import StoreSettings
from ._config import Config, Field, config
from .components import Component
from .container import SINGLETON, WORKER, Recipe, name_of
from .protocol import INTERNAL_ERROR
from .redis import RedisSettings

if TYPE_CHECKING:
    from docket import Docket
    from starlette.requests import Request

    from .app import QuickMCP

__all__ = ["Docket", "TasksComponent", "TasksSettings", "heartbeat"]

_log = logging.getLogger("kubed.mcp.tasks")

# The FastMCP and Starlette this module reaches into where they have no argument; a test
# for each fails when one moves:
# - the encryption key (``fastmcp_tasks.settings.tasks_settings.encryption_key``,
#   process-wide);
# - the worker's scheduling resolution (``server._worker.scheduling_resolution``);
# - ``docket_lifespan`` awaiting nothing between ``create_task(worker.run_forever())``
#   and its yield, which puts ``work``'s registration before the worker's first step;
# - ``_own_docket`` writing ``server._docket`` and ``server._worker``, which
#   FastMCP's handlers read;
# - Starlette's ``Request`` caching its headers in ``_headers`` over
#   ``scope["headers"]`` (``_Carry`` edits the list, then drops that cache).
_FASTMCP_CHECKED = "fastmcp 4.2.6, fastmcp-tasks 4.2.6, pydocket 0.33.2"

_NEEDS_EXTRA = "needs the tasks extra: pip install 'kubed-mcp[tasks]'"


def _docket_scheme(url: str) -> str:
    """The tasks URL's scheme, one Docket takes: ``memory``, ``redis`` or ``rediss``."""
    scheme = url.partition("://")[0].lower() if "://" in url else ""
    if scheme not in ("memory", "redis", "rediss"):
        raise ValueError(
            f"unknown scheme {scheme!r}; use memory://, redis:// or rediss://"
        )
    return scheme


@config("tasks")
class TasksSettings(Config):
    """How background tasks run: the Docket they keep their state in, and its worker.

    The URL defaults to ``redis.url`` under the ``redis`` store engine, else
    ``memory://``, and the name to ``<store_prefix>-tasks``, so Docket's keys stay apart
    from the store's on a shared Redis. Each value is given to FastMCP's
    ``TasksExtension`` explicitly, so ``FASTMCP_DOCKET_*`` is never read.
    """

    url: SecretStr | None = Field(
        None,
        doc=(
            "The tasks' engine, memory:// or redis://; redis.url with the redis store "
            "engine, else memory://, when unset."
        ),
        env="TASKS_URL",
        arg="--tasks-url",
    )
    name: str | None = Field(
        None,
        doc="The Docket's name; the store's prefix and -tasks when unset.",
        env="TASKS_NAME",
        arg="--tasks-name",
    )
    concurrency: int = Field(
        10,
        ge=1,
        doc="How many tasks the worker runs at once.",
        env="TASKS_CONCURRENCY",
        arg="--tasks-concurrency",
    )
    check_interval: float = Field(
        0.05,
        gt=0,
        doc="Seconds: the worker's minimum check interval and scheduling resolution.",
        env="TASKS_CHECK_INTERVAL",
        arg="--tasks-check-interval",
    )
    execution_ttl: float = Field(
        900,
        gt=0,
        doc="Seconds a finished task's record is kept.",
        env="TASKS_EXECUTION_TTL",
        arg="--tasks-execution-ttl",
    )
    encryption_key: SecretStr | None = Field(
        None,
        doc="Encrypts the request snapshot a task keeps; unencrypted when unset.",
        env="TASKS_ENCRYPTION_KEY",
        arg="--tasks-encryption-key",
    )

    @field_validator("url", mode="after")
    @classmethod
    def _known_scheme(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            _docket_scheme(value.get_secret_value())
        return value


@functools.cache
def _extension_class() -> type:
    """``_Tasks``, the ``TasksExtension`` subclass, made on first use."""
    try:
        from docket import Docket as docket_class
        from fastmcp_tasks import TasksExtension
        from fastmcp_tasks.settings import tasks_settings
    except ImportError as error:
        raise ImportError(f"TasksComponent {_NEEDS_EXTRA}") from error

    class _Tasks(TasksExtension):  # type: ignore[misc]
        """Overrides only ``lifespan``: the encryption key and the resolution."""

        def __init__(
            self,
            *,
            encryption_key: SecretStr | None,
            container: Any,
            before_drain: Sequence[Callable[[], Awaitable[None]]],
            work: Sequence[Callable[..., Any]],
            **settings: Any,
        ) -> None:
            super().__init__(**settings)
            self._encryption_key = encryption_key
            self._container = container
            self._before_drain = before_drain
            self._work = work

        def clone(self):
            # Mirrors fastmcp_tasks.extension.TasksExtension.clone (deepcopy, provider
            # shared, server unbound), plus what must stay by reference, the container
            # and a bound method's instance: a change there is to be noticed here.
            kept = {id(self._container): self._container}
            for each in (*self._before_drain, *self._work):
                kept[id(each)] = each
            provider = self._credential_provider
            kept[id(provider)] = provider
            extension = copy.deepcopy(self, kept)
            extension._server_ref = None
            return extension

        @asynccontextmanager
        async def lifespan(self):
            # TasksExtension takes no key: fastmcp-tasks reads this process-wide
            # setting on every snapshot. None included, so FASTMCP_TASKS_ENCRYPTION_KEY
            # is never read.
            earlier = tasks_settings.encryption_key
            tasks_settings.encryption_key = self._encryption_key
            try:
                async with AsyncExitStack() as stack:
                    # A work function (or a task=True tool's body) runs on the worker,
                    # outside any request: the worker's task, created while the
                    # lifespans below are entered, inherits the container to resolve
                    # from. Reset before serving, so a request handler (which under
                    # run() inherits this context) never sees it.
                    token = WORKER.set(self._container)
                    try:
                        await stack.enter_async_context(super().lifespan())
                        # No await before the worker's first step reads its resolution
                        # and its Docket's tasks.
                        self._set_resolution()
                        docket = self.server._docket  # type: ignore[attr-defined]
                        if docket is not None:
                            for fn in self._work:
                                docket.register(fn)
                        elif self._work:
                            await stack.enter_async_context(
                                _own_docket(
                                    self.server, self.docket_settings, self._work
                                )
                            )
                    finally:
                        WORKER.reset(token)
                    await stack.enter_async_context(self._serving_docket())
                    yield
            finally:
                tasks_settings.encryption_key = earlier

        @asynccontextmanager
        async def _serving_docket(self):
            container = self._container
            docket = self.server._docket  # type: ignore[attr-defined]
            if docket is None:
                container.register(docket_class, Recipe(_no_docket, SINGLETON))
            else:
                container.provide(docket_class, docket)
            try:
                yield
            finally:
                # Still inside the Docket's lifespan: FastMCP's drain cancels
                # the worker when this block exits.
                try:
                    await self._run_before_drain()
                finally:
                    container.register(docket_class, Recipe(_not_serving, SINGLETON))

        async def _run_before_drain(self) -> None:
            for fn in self._before_drain:
                try:
                    await self._container.call(fn)
                except Exception as error:  # noqa: BLE001  # TSK-5: never raised
                    # The type only: the text may carry what the fn held.
                    _log.error(
                        "tasks: before_drain %s raised %s",
                        name_of(fn),
                        type(error).__name__,
                    )

        def _set_resolution(self) -> None:
            server = self.server
            interval = self.docket_settings.minimum_check_interval
            try:
                worker = server._worker  # type: ignore[attr-defined]
            except AttributeError:
                _log.warning(
                    "tasks: the worker's scheduling resolution stays docket's default: "
                    "the server has no _worker (%s)",
                    _FASTMCP_CHECKED,
                )
                return
            if worker is None:  # no task tool, so no worker
                return
            if not hasattr(worker, "scheduling_resolution"):
                _log.warning(
                    "tasks: the worker's scheduling resolution stays docket's default: "
                    "the worker has no scheduling_resolution (%s)",
                    _FASTMCP_CHECKED,
                )
                return
            worker.scheduling_resolution = interval

    return _Tasks


@asynccontextmanager
async def _own_docket(
    server: Any, settings: Any, work: Sequence[Callable[..., Any]]
) -> AsyncIterator[None]:
    """A Docket and a Worker for ``work`` alone, as ``docket_lifespan`` runs them for
    task tools (QUE-3): FastMCP starts none when the server has no task tool."""
    from docket import Docket as docket_class
    from docket import Worker

    # No credential_provider: TasksComponent configures none today.
    async with docket_class(
        name=settings.name, url=settings.url, execution_ttl=settings.execution_ttl
    ) as docket:
        server._docket = docket
        try:
            for fn in work:
                docket.register(fn)
            options: dict[str, Any] = {
                "concurrency": settings.concurrency,
                "redelivery_timeout": settings.redelivery_timeout,
                "reconnection_delay": settings.reconnection_delay,
                "minimum_check_interval": settings.minimum_check_interval,
                "parent_task_spans": settings.parent_task_spans,
            }
            if settings.worker_name:
                options["name"] = settings.worker_name
            async with Worker(docket, **options) as worker:
                worker.scheduling_resolution = settings.minimum_check_interval
                server._worker = worker
                try:
                    running = asyncio.create_task(worker.run_forever())
                    try:
                        yield
                    finally:
                        running.cancel()
                        with suppress(asyncio.CancelledError):
                            await running
                finally:
                    server._worker = None
        finally:
            server._docket = None


def _not_serving() -> Any:
    raise LookupError(
        "Docket resolves only while the server serves: "
        "FastMCP starts it after the components"
    )


def _no_docket() -> Any:
    raise LookupError(
        "FastMCP started no Docket: the server has no task=True tool "
        "and the tasks component no work"
    )


class _Carry(Middleware):
    """Writes ``carry``'s values into each HTTP tool call's headers (TSK-6).

    FastMCP snapshots a request's headers for a task's worker after this runs, so the
    worker reads what ``carry`` resolved and never what the client sent under that name.
    """

    def __init__(self, carry: Callable[[Request], Mapping[str, str | None]]) -> None:
        self._carry = carry

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        try:
            request = get_http_request()
        except RuntimeError:  # not HTTP: nothing to carry
            return await call_next(context)
        try:
            self._write(request)
        except Exception as error:  # noqa: BLE001  # any carry fault fails the call
            # The type only: the text may carry what the request held.
            _log.error(
                "tasks: carry raised %s for tool %r",
                type(error).__name__,
                context.message.name,
            )
            raise MCPError(
                INTERNAL_ERROR, "the request's carried values failed"
            ) from None
        return await call_next(context)

    def _write(self, request: Request) -> None:
        values: dict[bytes, bytes | None] = {}
        for name, value in self._carry(request).items():
            if not isinstance(name, str) or not (
                value is None or isinstance(value, str)
            ):
                raise TypeError("a carried name and value are str")
            values[name.lower().encode("latin-1")] = (
                None if value is None else value.encode("latin-1")
            )
        # Starlette's Headers reads this list, cached: edited in place.
        headers = request.scope["headers"]
        headers[:] = [(k, v) for k, v in headers if k.lower() not in values]
        headers.extend((k, v) for k, v in values.items() if v is not None)
        # Starlette's Request caches its Headers; a middleware ahead of this one that
        # built its own Request over the scope rebinds the list above. FastMCP's
        # snapshot reads this request's cache, so rebuild it from the scope.
        request.__dict__.pop("_headers", None)


def _callables(name: str, given: Sequence[Any]) -> tuple[Any, ...]:
    if isinstance(given, str | bytes) or not hasattr(given, "__iter__"):
        raise TypeError(f"{name}= takes a sequence of callables")
    checked = tuple(given)
    for each in checked:
        if not callable(each):
            raise TypeError(f"{name}= takes callables, got {type(each).__name__}")
    return checked


class TasksComponent(Component):
    """Runs FastMCP's ``TasksExtension`` on the ``tasks`` section's URL, or its
    default."""

    section = TasksSettings

    def __init__(
        self,
        *,
        before_drain: Sequence[Callable[[], Awaitable[None]]] = (),
        carry: Callable[[Request], Mapping[str, str | None]] | None = None,
        work: Sequence[Callable[..., Any]] = (),
    ) -> None:
        _extension_class()
        self._before_drain = _callables("before_drain", before_drain)
        if carry is not None and not callable(carry):
            raise TypeError(f"carry= takes a callable, got {type(carry).__name__}")
        self._carry = carry
        self._work = _callables("work", work)

    def register(self, mcp: QuickMCP, section: BaseModel | None) -> None:
        settings = cast("TasksSettings", section)
        store = cast("StoreSettings", mcp._provided[StoreSettings])
        if settings.url is not None:
            url = settings.url.get_secret_value()
        elif store.engine == "redis":
            redis = cast("RedisSettings", mcp._provided[RedisSettings])
            url = redis.url.get_secret_value()
        else:
            url = "memory://"
        name = settings.name or f"{mcp.store_prefix}-tasks"
        key = settings.encryption_key
        if name == mcp.store_prefix:
            raise ValueError(
                "TASKS_NAME and STORE_PREFIX name the same prefix: Docket's keys "
                "would sit under the store's"
            )
        from docket import Docket as docket_class

        # A singleton recipe, so resolve() runs it and its reason reaches the caller
        # (a factory that raises is never cached).
        mcp._container.register(docket_class, Recipe(_not_serving, SINGLETON))
        if self._carry is not None:
            mcp.add_middleware(_Carry(self._carry))
        mcp.add_extension(
            _extension_class()(
                url=url,
                name=name,
                concurrency=settings.concurrency,
                minimum_check_interval=timedelta(seconds=settings.check_interval),
                execution_ttl=timedelta(seconds=settings.execution_ttl),
                container=mcp._container,
                before_drain=self._before_drain,
                work=self._work,
                encryption_key=key,
            )
        )


def __getattr__(name: str) -> Any:
    if name == "Docket":
        try:
            from docket import Docket as docket_class
        except ImportError as error:
            raise ImportError(f"Docket {_NEEDS_EXTRA}") from error
        return docket_class
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# -- heartbeat


class Beat:
    """What ``heartbeat`` yields: ``now()`` reports at once and restarts the timer."""

    def __init__(
        self, report: Callable[[str | None], Awaitable[None]], wake: asyncio.Event
    ) -> None:
        self._report = report
        self._wake = wake

    async def now(self, message: str | None = None) -> None:
        """Report now, as on a step change; the next timed report counts from here."""
        await self._report(message)
        self._wake.set()


@asynccontextmanager
async def heartbeat(
    ctx: Any,
    *,
    every: float = 15.0,
    message: str | Callable[[], str],
    total: float | None = None,
    progress: Callable[[], float] | None = None,
) -> AsyncIterator[Beat]:
    """Report progress through ``ctx.report_progress`` while the block runs (TSK-10).

    Reports on entry, then every ``every`` seconds. FastMCP routes each report (TSK-11).
    """
    if every <= 0:
        raise ValueError(f"every must be above 0, not {every!r}")
    wake = asyncio.Event()
    if ctx is None:

        async def nothing(message: str | None) -> None:
            return None

        yield Beat(nothing, wake)
        return

    started = time.monotonic()
    last = -math.inf
    warned = False
    closed = False
    lock = asyncio.Lock()

    async def report(override: str | None) -> None:
        nonlocal last, warned
        async with lock:
            if closed:
                return
            try:
                text = override
                if text is None:
                    text = message() if callable(message) else message
                value = progress() if progress else time.monotonic() - started
                if last > -math.inf:
                    value = max(value, math.nextafter(last, math.inf))
                last = value
                await ctx.report_progress(value, total, text)
            except Exception as error:  # noqa: BLE001 - a report never fails the block
                if not warned:
                    warned = True
                    _log.warning("heartbeat report failed: %s", type(error).__name__)

    beat = Beat(report, wake)

    async def loop() -> None:
        while True:
            try:
                await asyncio.wait_for(wake.wait(), every)
            except TimeoutError:
                await report(None)
            else:
                wake.clear()

    await report(None)
    task = asyncio.create_task(loop())
    try:
        yield beat
    finally:
        closed = True
        task.cancel()
        await asyncio.wait([task])
