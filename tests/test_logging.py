"""The ``logging`` section every server has."""

from __future__ import annotations

import re
from typing import Literal

import pytest

from kubed.mcp import Field, QuickMCP, ServingSettings, config, load_config
from kubed.mcp._config import _compose
from kubed.mcp.logs import DEFAULT_FORMAT

pytestmark = pytest.mark.unit


def test_every_server_has_the_logging_section_at_its_defaults() -> None:
    s = QuickMCP("t", environ={}).config.logging
    assert (s.level, s.format, s.levels, s.client_level) == (
        "INFO",
        DEFAULT_FORMAT,
        {},
        None,
    )
    assert "log_level" not in ServingSettings.model_fields


@pytest.mark.parametrize(
    ("path", "env", "arg"),
    [
        ("logging.level", "LOG_LEVEL", "--log-level"),
        ("logging.format", "LOG_FORMAT", "--log-format"),
        ("logging.levels", "LOG_LEVELS", "--log-levels"),
        ("logging.client_level", "LOG_CLIENT_LEVEL", "--log-client-level"),
    ],
)
def test_each_item_has_its_env_and_flag(path, env, arg) -> None:
    item = {i.path: i for i in _compose([]).items}[path]
    assert (item.env, item.arg) == (env, arg)


@pytest.mark.parametrize("given", ["info", "Debug", "WARNING"])
def test_the_level_is_read_case_insensitively(given) -> None:
    assert (
        QuickMCP("t", environ={"LOG_LEVEL": given}).config.logging.level
        == given.upper()
    )
    assert (
        QuickMCP("t", environ={}, argv=["--log-level", given]).config.logging.level
        == given.upper()
    )


def test_levels_read_a_json_object_case_insensitively() -> None:
    cfg = load_config(environ={"LOG_LEVELS": '{" httpx ": "debug"}'}).config
    assert cfg.logging.levels == {"httpx": "DEBUG"}


@pytest.mark.parametrize(
    ("environ", "line"),
    [
        ({"LOG_LEVEL": "loud"}, "logging.level (env LOG_LEVEL)"),
        ({"LOG_LEVELS": '{"": "INFO"}'}, "a logger name in levels is blank"),
        ({"LOG_LEVELS": '{"x": "LOUD"}'}, "logging.levels"),
        ({"LOG_FORMAT": "%(message"}, "is not a %-style log format"),
        ({"LOG_CLIENT_LEVEL": "loud"}, "logging.client_level"),
    ],
)
def test_what_the_section_refuses(environ, line) -> None:
    with pytest.raises(ValueError, match=re.escape(line)):
        load_config(environ=environ)


def test_the_client_level_reaches_fastmcp() -> None:
    mcp = QuickMCP("t", environ={"LOG_CLIENT_LEVEL": "Warning"})
    assert mcp.server.client_log_level == "warning"


def test_a_client_log_level_option_is_refused() -> None:
    with pytest.raises(
        TypeError, match=r"set logging\.client_level in the config \(LOG_CLIENT_LEVEL"
    ):
        QuickMCP("t", environ={}, client_log_level="info")


def test_a_serving_subclass_restating_log_level_clashes() -> None:
    @config("serving")
    class S(ServingSettings):
        log_level: Literal["INFO"] = Field("INFO", env="LOG_LEVEL", arg="--log-level")

    with pytest.raises(ValueError, match="'LOG_LEVEL' is declared by both"):
        load_config(sections=[S], environ={})


def test_logging_is_hookable_last() -> None:
    from kubed.mcp.logs import LoggingSettings

    calls: list[str] = []

    def serving(config):
        calls.append("serving")
        return ServingSettings()

    def logging_(config):
        calls.append("logging")
        return LoggingSettings(level="DEBUG")

    mcp = QuickMCP("t", hooks={"serving": serving, "logging": logging_}, environ={})
    assert calls == ["serving", "logging"]
    assert mcp.config.logging.level == "DEBUG"
    assert mcp.config_sources["logging.level"].kind == "hook"
