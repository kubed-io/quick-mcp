"""Background tasks on the store's URL: ``TasksComponent`` runs FastMCP's extension.

The protocol, the ``tasks/*`` methods and the worker are FastMCP's; this module only
gives the extension its arguments from the ``tasks`` section. It imports no
``fastmcp_tasks`` or ``docket`` at module level: the extension class is made when a
``TasksComponent`` is, and needs ``kubed-mcp[tasks]``.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel, SecretStr, field_validator

from ._builtins import StoreSettings, _scheme
from ._config import Config, Field, config
from .components import Component

if TYPE_CHECKING:
    from docket import Docket
    from starlette.requests import Request

    from .app import QuickMCP

__all__ = ["Docket", "TasksComponent", "TasksSettings"]

_log = logging.getLogger("kubed.mcp.tasks")

# The FastMCP this module reaches into where FastMCP has no argument: the encryption
# key (``fastmcp_tasks.settings.tasks_settings.encryption_key``, process-wide) and the
# worker's scheduling resolution (``server._worker.scheduling_resolution``). A test for
# each fails when FastMCP moves it.
_FASTMCP_CHECKED = "fastmcp 4.2.6, fastmcp-tasks 4.2.6, pydocket 0.33.2"

_NEEDS_EXTRA = "needs the tasks extra: pip install 'kubed-mcp[tasks]'"


@config("tasks")
class TasksSettings(Config):
    """How background tasks run: the Docket they keep their state in, and its worker.

    The URL and prefix default to the store's, with ``-tasks`` after the prefix so
    Docket's keys stay apart from the store's on a shared Redis. Each value is given to
    FastMCP's ``TasksExtension`` explicitly, so ``FASTMCP_DOCKET_*`` is never read.
    """

    url: SecretStr | None = Field(
        None,
        doc="The tasks' engine, memory:// or redis://; the store's url when unset.",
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
            _scheme(value.get_secret_value())
        return value


@functools.cache
def _extension_class() -> type:
    """``_Tasks``, the ``TasksExtension`` subclass, made on first use."""
    try:
        from fastmcp_tasks import TasksExtension
        from fastmcp_tasks.settings import tasks_settings
    except ImportError as error:
        raise ImportError(f"TasksComponent {_NEEDS_EXTRA}") from error

    class _Tasks(TasksExtension):  # type: ignore[misc]
        """Overrides only ``lifespan``: the encryption key and the resolution."""

        def __init__(
            self,
            *,
            encryption_key: str | None,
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

        @asynccontextmanager
        async def lifespan(self):
            # TasksExtension takes no key: fastmcp-tasks reads this process-wide
            # setting on every snapshot. None included, so FASTMCP_TASKS_ENCRYPTION_KEY
            # is never read.
            earlier = tasks_settings.encryption_key
            tasks_settings.encryption_key = (
                None
                if self._encryption_key is None
                else SecretStr(self._encryption_key)
            )
            try:
                async with super().lifespan():
                    # No await before the worker's first step reads its resolution.
                    self._set_resolution()
                    yield
            finally:
                tasks_settings.encryption_key = earlier

        def _set_resolution(self) -> None:
            server = self.server
            interval = self._settings.minimum_check_interval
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


def _callables(name: str, given: Sequence[Any]) -> tuple[Any, ...]:
    if isinstance(given, str | bytes) or not hasattr(given, "__iter__"):
        raise TypeError(f"{name}= takes a sequence of callables")
    checked = tuple(given)
    for each in checked:
        if not callable(each):
            raise TypeError(f"{name}= takes callables, got {type(each).__name__}")
    return checked


class TasksComponent(Component):
    """Runs FastMCP's ``TasksExtension`` on the ``tasks`` section's URL."""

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
        url = (settings.url or store.url).get_secret_value()
        name = settings.name or f"{store.prefix or mcp.server.name}-tasks"
        key = settings.encryption_key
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
                encryption_key=None if key is None else key.get_secret_value(),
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
