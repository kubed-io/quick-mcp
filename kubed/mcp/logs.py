"""The ``logging`` section every server has: the level, the format and the per-logger
levels the server's logging is set up with.

This module imports no FastMCP, so the section can be declared and its schema written
without loading it.
"""

from __future__ import annotations

import logging
from typing import Literal

from pydantic import field_validator

from ._config import Config, Field, config

__all__ = ["LoggingSettings"]

Level = Literal["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"]
ClientLevel = Literal[
    "debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"
]
DEFAULT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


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
