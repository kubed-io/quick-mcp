"""The ``logging`` section every server has: the level, the format and the per-logger
levels the server's logging is set up with.

This module imports no FastMCP, so the section can be declared and its schema written
without loading it.
"""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Callable
from typing import Any, Literal

from pydantic import field_validator

from ._config import Config, Field, _userinfo_masked, config

__all__ = ["LoggingSettings", "Logs"]

Level = Literal["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"]
ClientLevel = Literal[
    "debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"
]
DEFAULT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")

# FastMCP, the MCP SDK and uvicorn each put handlers and a level on their own loggers;
# the setup takes them off so their records reach the one handler on root.
LIBRARY_LOGGERS = ("fastmcp", "mcp", "uvicorn", "uvicorn.error", "uvicorn.access")
# Loggers that write a line per request: closed below WARNING unless the level is DEBUG.
TRAFFIC_LOGGERS = ("uvicorn.access", "httpx", "httpx2")
# Loggers that can write a call's arguments, which `levels` never opens below `at`.
HELD_LOGGERS = {
    "fastmcp.server.mixins.mcp_operations": logging.INFO,  # a call's arguments
    "mcp.server.sse": logging.INFO,  # each JSON-RPC body
    "fastmcp.server.context.to_client": logging.INFO,  # every ctx.log message
}
# Loggers whose records can quote a URL a client sent, userinfo and all: FastMCP writes
# ``Error reading resource '<uri>'`` on the first, a provider's failed lookup
# ``Error during get_resource('<uri>')`` on the second, and the plugin layer's failed
# pin carries the read's address in its traceback on the third. The library layer writes
# a hook's failure on the fourth, whose traceback can quote a URL the hook reached. A
# logger's filters see only its own records, never a child's, so the mask goes on the
# logger that writes it.
MASKED_LOGGERS = (
    "fastmcp.server.server",
    "fastmcp.server.providers.aggregate",
    "kubed.mcp.plugins",
    "kubed.mcp.resources",
)


def _a_provider_error(record: logging.LogRecord) -> bool:
    """FastMCP's provider error: a warning, with no traceback."""
    return record.getMessage().startswith("Error during ")


def _a_failure(record: logging.LogRecord) -> bool:
    """The plugin layer's pin failure, its one record with a traceback."""
    return bool(record.exc_info or record.exc_text)


# Of those, the loggers whose other lines name addresses with an ``@`` the mask would
# take for the end of userinfo, so only the record that can quote a sent URL is masked:
# FastMCP keys a component ``resource:skill://lib/guide/SKILL.md@`` in its duplicate
# warning, and the plugin layer names its own addresses (``agent://t/review@beta.md``).
_MASKED_ONLY: dict[str, Callable[[logging.LogRecord], bool]] = {
    "fastmcp.server.providers.aggregate": _a_provider_error,
    "kubed.mcp.plugins": _a_failure,
}


@config("logging")
class LoggingSettings(Config):
    """The ``logging`` section, registered in every server.

    ``level`` is the root logger's, ``levels`` sets a logger's own over it, and
    ``client_level`` is the least severe message FastMCP sends the client. Levels are
    read case-insensitively. A server changes a default by subclassing it, marked
    ``@config("logging")``, and restates ``Field(default, env=..., arg=...)`` on each
    field it changes.
    """

    level: Level = Field(
        "INFO",
        doc="The root logger's level.",
        env="LOG_LEVEL",
        arg="--log-level",
    )
    format: str = Field(
        DEFAULT_FORMAT,
        doc="The %-style format of every log line.",
        env="LOG_FORMAT",
        arg="--log-format",
    )
    levels: dict[str, Level] = Field(
        default_factory=dict,
        doc="A logger's own level, by logger name, over the root's.",
        env="LOG_LEVELS",
        arg="--log-levels",
    )
    client_level: ClientLevel | None = Field(
        None,
        doc="The least severe log message the server sends the client; None leaves "
        "FastMCP's own.",
        env="LOG_CLIENT_LEVEL",
        arg="--log-client-level",
    )

    @field_validator("level", mode="before")
    @classmethod
    def _upper(cls, value: object) -> object:
        """``info`` reads as ``INFO``, as FastMCP's own settings read it."""
        return value.upper() if isinstance(value, str) else value

    @field_validator("levels", mode="before")
    @classmethod
    def _levels_read(cls, value: object) -> object:
        """Each name stripped and each level upper-cased."""
        if not isinstance(value, dict):
            return value
        return {
            (k.strip() if isinstance(k, str) else k): (
                v.upper() if isinstance(v, str) else v
            )
            for k, v in value.items()
        }

    @field_validator("levels")
    @classmethod
    def _no_blank_name(cls, value: dict[str, Level]) -> dict[str, Level]:
        if any(not name for name in value):
            raise ValueError("a logger name in levels is blank")
        return value

    @field_validator("client_level", mode="before")
    @classmethod
    def _lower(cls, value: object) -> object:
        return value.lower() if isinstance(value, str) else value

    @field_validator("format")
    @classmethod
    def _percent_style(cls, value: str) -> str:
        try:
            logging.PercentStyle(value).validate()
        except ValueError:
            raise ValueError("is not a %-style log format") from None
        return value


class _Missing(dict):
    """A record's attributes, with ``-`` for one it lacks."""

    def __missing__(self, key: str) -> str:
        return "-"


class _Formatter(logging.Formatter):
    """``asctime`` in UTC as ``2026-12-03T10:00:00Z``; a ``%(name)s`` the record lacks
    is written ``-``, so ``%(otelTraceID)s`` is harmless with ``otel`` off."""

    def __init__(self, fmt: str) -> None:
        super().__init__(fmt)

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created))

    def formatMessage(self, record: logging.LogRecord) -> str:
        return self._fmt % _Missing(record.__dict__) if self._fmt else ""


class _CallableFilter(logging.Filter):
    """A plain function as a filter, found again by the function it wraps."""

    def __init__(self, fn: Callable[[logging.LogRecord], bool]) -> None:
        super().__init__()
        self.fn = fn

    def filter(self, record: logging.LogRecord) -> bool:
        return bool(self.fn(record))


class _MaskUserinfo(logging.Filter):
    """Each credential in a record's message and traceback written ``***``, as the
    boot line masks it (CFG-19, CFG-22). It never drops a record.

    Only a record whose text held one is rewritten: its message becomes the masked
    text with no arguments. A traceback that masking changed is kept as text only, in
    ``exc_text``, and ``exc_info`` is cleared so no handler renders the exception again.
    With ``only``, a record it does not hold goes on untouched.
    """

    def __init__(self, only: Callable[[logging.LogRecord], bool] | None = None) -> None:
        super().__init__()
        self.only = only

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if self.only is not None and not self.only(record):
                return True
            message = record.getMessage()
        except Exception:  # noqa: BLE001  # a broken record is the handler's to report
            return True
        masked = _userinfo_masked(message)
        if masked != message:
            record.msg, record.args = masked, None
        if record.exc_info or record.exc_text:
            text = record.exc_text or logging.Formatter().formatException(
                record.exc_info  # type: ignore[arg-type]
            )
            masked = _userinfo_masked(text)
            if masked != text:
                record.exc_text, record.exc_info = masked, None
        return True


_MASKS = {name: _MaskUserinfo(_MASKED_ONLY.get(name)) for name in MASKED_LOGGERS}

# At DEBUG the websockets library writes each header of a handshake on the logger
# uvicorn hands it: ``< %s: %s`` for the request's, ``> %s: %s`` for the response's.
_HANDSHAKE_LOGGER = "uvicorn.error"
_HEADER_LINES = ("< %s: %s", "> %s: %s")


def _bearer_masked(record: logging.LogRecord) -> bool:
    """A handshake's ``Authorization`` line with its value written ``***`` (AUTH-14).
    It never drops a record."""
    args = record.args
    if (
        record.msg in _HEADER_LINES
        and isinstance(args, tuple)
        and len(args) == 2
        and str(args[0]).lower() == "authorization"
    ):
        record.args = (args[0], "***")
    return True


def _number(level: str) -> int:
    return logging.getLevelNamesMapping()[level]


def _checked(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("a logger name is blank")
    return name.strip()


class Logs:
    """The process's logging: one handler on root, the levels computed from the
    ``logging`` section, and the calls a component makes to hold, mark or filter a
    logger. ``LOGS`` is the one instance; every call may come before or after the
    setup, since a call after it applies at once and one before it applies with it.
    """

    def __init__(self) -> None:
        self._reset()
        for name, mask in _MASKS.items():
            self.filter(name, mask)
        self.filter(_HANDSHAKE_LOGGER, _bearer_masked)

    def _reset(self) -> None:
        """Forget the settings, holds, traffic, touched loggers and handler."""
        self._settings: LoggingSettings | None = None
        self._holds: dict[str, int] = {}
        self._traffic: list[str] = []
        self._touched: set[str] = set()
        self._handler: logging.Handler | None = None
        self._full = False  # the Cli's full setup has run

    @property
    def level(self) -> str:
        """The name of root's effective level."""
        return logging.getLevelName(logging.getLogger().getEffectiveLevel())

    def hold(self, name: str, at: Level = "INFO") -> None:
        """Keep a logger, and its children, at ``at`` or above whatever ``levels`` says.

        Raises:
            ValueError: ``name`` is blank or ``at`` is not a level.
        """
        name = _checked(name)
        upper = at.upper() if isinstance(at, str) else at
        if upper not in _LEVELS:
            raise ValueError(f"{at!r} is not a level: one of {', '.join(_LEVELS)}")
        self._holds[name] = max(self._holds.get(name, 0), _number(upper))
        self._apply()

    def traffic(self, name: str) -> None:
        """Mark a logger as writing a line per request: below the level, WARNING."""
        name = _checked(name)
        if name not in self._traffic:
            self._traffic.append(name)
        self._apply()

    def filter(
        self, name: str, f: logging.Filter | Callable[[logging.LogRecord], bool]
    ) -> None:
        """Add a filter to a logger, once."""
        logger = logging.getLogger(_checked(name))
        if hasattr(f, "filter"):
            logger.addFilter(f)  # type: ignore[arg-type]
            return
        if not any(getattr(g, "fn", None) is f for g in logger.filters):
            logger.addFilter(_CallableFilter(f))  # type: ignore[arg-type]

    def _setup(self, settings: LoggingSettings, *, replace_root: bool) -> None:
        """Put the handler, format and levels in place.

        ``replace_root`` is the CLI's: the first call takes root's handlers off for
        ours.
        Without it, ours goes only on a bare root. A later call updates the format and
        puts ours back if it is gone, leaving a handler it did not install alone.
        """
        # FastMCP puts its Rich handler on import: taken off below, so it must exist.
        import fastmcp  # noqa: F401

        root = logging.getLogger()
        self._settings = settings
        self._full = self._full or replace_root
        if self._handler is None and (replace_root or not root.handlers):
            if replace_root:
                for handler in list(root.handlers):
                    root.removeHandler(handler)
            self._handler = logging.StreamHandler(sys.stderr)
        if self._handler is not None:
            self._handler.setFormatter(_Formatter(settings.format))
            if self._handler not in root.handlers and (
                replace_root or not root.handlers
            ):
                root.addHandler(self._handler)
        root.setLevel(settings.level)
        self._apply()

    def _apply(self) -> None:
        """Recompute every level the setup owns, from nothing."""
        settings = self._settings
        if settings is None:
            return
        for name in self._touched:
            logging.getLogger(name).setLevel(logging.NOTSET)
        self._touched = set()

        def put(name: str, level: int) -> None:
            logging.getLogger(name).setLevel(level)
            self._touched.add(name)

        for name in LIBRARY_LOGGERS:
            logger = logging.getLogger(name)
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
            logger.propagate = True
            put(name, logging.NOTSET)
        root_level = _number(settings.level)
        traffic = (
            logging.NOTSET
            if root_level <= logging.DEBUG
            else max(logging.WARNING, root_level)
        )
        for name in (*TRAFFIC_LOGGERS, *self._traffic):
            put(name, traffic)
        for name, level in settings.levels.items():
            put(name, _number(level))
        holds: dict[str, Any] = {**HELD_LOGGERS}
        for name, at in self._holds.items():
            holds[name] = max(holds.get(name, 0), at)
        for name, held in holds.items():
            # a held ancestor's floor covers its children, so the child takes the max
            at = max([held, *(a for k, a in holds.items() if name.startswith(k + "."))])
            logger = logging.getLogger(name)
            own = settings.levels.get(name, logging.NOTSET)
            logger.setLevel(logging.NOTSET)  # its own old level isn't one to follow
            effective = logger.getEffectiveLevel()
            if own != logging.NOTSET:
                effective = max(effective, _number(own))
            put(name, max(at, effective))
            for key, level in settings.levels.items():
                if key.startswith(name + "."):
                    put(key, max(at, _number(level)))


LOGS = Logs()
