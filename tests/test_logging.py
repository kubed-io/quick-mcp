"""The ``logging`` section every server has."""

from __future__ import annotations

import logging
import re
import sys
from typing import Literal

import pytest
from fastmcp import Context

from kubed.mcp import (
    Field,
    Inject,
    Logs,
    QuickMCP,
    ServerSettings,
    _otel,
    config,
    load_config,
)
from kubed.mcp._config import _compose
from kubed.mcp.logs import (
    DEFAULT_FORMAT,
    LIBRARY_LOGGERS,
    LOGS,
    TRAFFIC_LOGGERS,
    LoggingSettings,
)

pytestmark = pytest.mark.unit


def test_every_server_has_the_logging_section_at_its_defaults() -> None:
    s = QuickMCP("t", environ={}).config.logging
    assert (s.level, s.format, s.levels, s.client_level) == (
        "INFO",
        DEFAULT_FORMAT,
        {},
        None,
    )
    assert "log_level" not in ServerSettings.model_fields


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


def test_a_server_subclass_restating_log_level_clashes() -> None:
    @config("server")
    class S(ServerSettings):
        log_level: Literal["INFO"] = Field("INFO", env="LOG_LEVEL", arg="--log-level")

    with pytest.raises(ValueError, match="'LOG_LEVEL' is declared by both"):
        load_config(sections=[S], environ={})


def test_logging_is_hookable_last() -> None:
    from kubed.mcp.logs import LoggingSettings

    calls: list[str] = []

    def server(config):
        calls.append("server")
        return ServerSettings()

    def logging_(config):
        calls.append("logging")
        return LoggingSettings(level="DEBUG")

    mcp = QuickMCP("t", hooks={"server": server, "logging": logging_}, environ={})
    assert calls == ["server", "logging"]
    assert mcp.config.logging.level == "DEBUG"
    assert mcp.config_sources["logging.level"].kind == "hook"


# -- the setup and Logs

HELD = "fastmcp.server.mixins.mcp_operations"


def _bare_root():
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    return root


def test_the_full_setup_leaves_one_stderr_handler_on_root(logs_kept, capsys) -> None:
    logging.getLogger().addHandler(logging.StreamHandler(sys.stdout))
    LOGS._setup(LoggingSettings(), replace_root=True)
    logging.getLogger("kubed.x").info("hello")
    out, err = capsys.readouterr()
    assert out == ""
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ INFO kubed.x: hello\n", err)


def test_the_embedded_setup_adds_a_handler_only_to_a_bare_root(logs_kept) -> None:
    root = logging.getLogger()
    kept = list(root.handlers)
    assert kept  # pytest's
    LOGS._setup(LoggingSettings(), replace_root=False)
    assert root.handlers == kept
    LOGS._reset()
    _bare_root()
    LOGS._setup(LoggingSettings(), replace_root=False)
    assert len(root.handlers) == 1


def test_a_second_full_setup_keeps_a_handler_it_did_not_install(logs_kept) -> None:
    root = logging.getLogger()
    LOGS._setup(LoggingSettings(), replace_root=True)
    ours = LOGS._handler
    other = logging.StreamHandler()
    root.addHandler(other)
    LOGS._setup(
        LoggingSettings(level="WARNING", format="%(message)s"), replace_root=True
    )
    assert other in root.handlers and root.handlers.count(ours) == 1
    assert ours.formatter._fmt == "%(message)s" and root.level == logging.WARNING


def test_the_libraries_loggers_lose_their_handlers_and_level(logs_kept) -> None:
    import fastmcp  # noqa: F401

    LOGS._setup(LoggingSettings(level="DEBUG"), replace_root=True)
    for name in LIBRARY_LOGGERS:
        lg = logging.getLogger(name)
        assert (lg.handlers, lg.propagate, lg.level) == ([], True, logging.NOTSET)


@pytest.mark.parametrize(
    ("level", "traffic"),
    [("DEBUG", logging.NOTSET), ("INFO", logging.WARNING), ("ERROR", logging.ERROR)],
)
def test_traffic_never_opens_below_the_level(logs_kept, level, traffic) -> None:
    LOGS._setup(LoggingSettings(level=level), replace_root=True)
    assert {logging.getLogger(n).level for n in TRAFFIC_LOGGERS} == {traffic}


def test_levels_win_over_the_defaults(logs_kept, capsys) -> None:
    LOGS._setup(
        LoggingSettings(levels={"httpx": "DEBUG", "kubed.x": "DEBUG"}),
        replace_root=True,
    )
    assert logging.getLogger("httpx").level == logging.DEBUG
    logging.getLogger("kubed.x").debug("deep")
    assert "kubed.x: deep" in capsys.readouterr().err


def test_levels_never_open_a_held_logger_or_its_children(logs_kept, capsys) -> None:
    LOGS._setup(
        LoggingSettings(
            level="DEBUG",
            levels={"fastmcp": "DEBUG", f"{HELD}.x": "DEBUG"},
        ),
        replace_root=True,
    )
    for name in (HELD, f"{HELD}.x"):
        logging.getLogger(name).debug("call_tool x with {'password': 'pw'}")
    assert "pw" not in capsys.readouterr().err


def test_a_hold_follows_a_higher_level(logs_kept) -> None:
    LOGS._setup(LoggingSettings(level="WARNING"), replace_root=True)
    assert logging.getLogger(HELD).level == logging.WARNING


def test_a_held_ancestor_floors_a_held_child(logs_kept) -> None:
    LOGS.hold("fastmcp", "WARNING")
    LOGS._setup(LoggingSettings(level="DEBUG"), replace_root=True)
    assert logging.getLogger(HELD).level == logging.WARNING
    assert logging.getLogger("fastmcp").level == logging.WARNING


def test_a_hold_after_the_setup_applies_at_once(logs_kept) -> None:
    LOGS._setup(LoggingSettings(level="DEBUG"), replace_root=True)
    LOGS.hold("selenium.webdriver.remote.remote_connection")
    assert (
        logging.getLogger("selenium.webdriver.remote.remote_connection").level
        == logging.INFO
    )


def test_a_hold_before_the_setup_applies_with_it(logs_kept) -> None:
    LOGS.hold("a.held", "warning")
    assert logging.getLogger("a.held").level == logging.NOTSET
    LOGS._setup(LoggingSettings(level="DEBUG"), replace_root=True)
    assert logging.getLogger("a.held").level == logging.WARNING


@pytest.mark.parametrize("name, at", [("", "INFO"), ("  ", "INFO"), ("x", "LOUD")])
def test_a_bad_hold_is_a_value_error(logs_kept, name, at) -> None:
    with pytest.raises(ValueError):
        LOGS.hold(name, at)


def test_a_second_setup_leaves_no_level_behind(logs_kept) -> None:
    LOGS._setup(LoggingSettings(levels={"kubed.once": "DEBUG"}), replace_root=True)
    assert logging.getLogger("kubed.once").level == logging.DEBUG
    LOGS._setup(LoggingSettings(), replace_root=True)
    assert logging.getLogger("kubed.once").level == logging.NOTSET


def test_traffic_marks_a_servers_own_logger(logs_kept) -> None:
    LOGS._setup(LoggingSettings(), replace_root=True)
    LOGS.traffic("kb.webdav")
    assert logging.getLogger("kb.webdav").level == logging.WARNING


def test_filter_is_added_once(logs_kept) -> None:
    def keep(record) -> bool:
        return True

    LOGS.filter("kubed.f", keep)
    LOGS.filter("kubed.f", keep)
    flt = logging.Filter()
    LOGS.filter("kubed.f", flt)
    LOGS.filter("kubed.f", flt)
    assert len(logging.getLogger("kubed.f").filters) == 2


def test_level_is_roots_effective_level(logs_kept) -> None:
    LOGS._setup(LoggingSettings(level="WARNING"), replace_root=True)
    assert LOGS.level == "WARNING"


def test_a_missing_attribute_is_written_as_a_dash(logs_kept, capsys) -> None:
    LOGS._setup(
        LoggingSettings(format="%(otelTraceID)s %(message)s"), replace_root=True
    )
    logging.getLogger("x").warning("hi")
    assert capsys.readouterr().err == "- hi\n"


def test_the_otel_snapshot_keeps_the_setups_handler(logs_kept) -> None:
    LOGS._setup(LoggingSettings(), replace_root=True)
    root = logging.getLogger()
    ours = list(root.handlers)
    with _otel._logging_kept():
        root.addHandler(logging.StreamHandler())
        root.setLevel(logging.DEBUG)
    assert root.handlers == ours and root.level == logging.INFO


def test_a_record_factorys_message_reaches_the_line(logs_kept, capsys) -> None:
    class Traced(logging.LogRecord):
        def getMessage(self) -> str:
            return super().getMessage() + " trace_id=abc"

    old = logging.getLogRecordFactory()
    logging.setLogRecordFactory(lambda *a, **k: Traced(*a, **k))
    try:
        LOGS._setup(LoggingSettings(), replace_root=True)
        logging.getLogger("t").info("m")
    finally:
        logging.setLogRecordFactory(old)
    assert capsys.readouterr().err.endswith("INFO t: m trace_id=abc\n")


def test_every_server_shares_the_process_logs() -> None:
    a, b = QuickMCP("a", environ={}), QuickMCP("b", environ={})
    assert a.logs is b.logs is LOGS

    @a.tool
    def which(logs: Inject[Logs]) -> str:
        return str(logs is LOGS)

    import asyncio

    from fastmcp import Client

    async def call() -> str:
        async with Client(a.server) as c:
            return (await c.call_tool("which", {})).data

    assert asyncio.run(call()) == "True"


def test_all_three_held_loggers_stay_at_info(logs_kept) -> None:
    from kubed.mcp.logs import HELD_LOGGERS

    assert set(HELD_LOGGERS) == {
        HELD,
        "mcp.server.sse",
        "fastmcp.server.context.to_client",
    }
    levels = {}
    for name in HELD_LOGGERS:
        levels[name] = "DEBUG"
        levels[f"{name}.child"] = "DEBUG"
    LOGS._setup(LoggingSettings(level="DEBUG", levels=levels), replace_root=True)
    for name in levels:
        assert logging.getLogger(name).level == logging.INFO


def test_a_blank_filter_name_is_a_value_error(logs_kept) -> None:
    with pytest.raises(ValueError):
        LOGS.filter("", logging.Filter())


# -- run() ---------------------------------------------------------------------


def test_run_gives_uvicorn_no_log_config(monkeypatch, logs_kept) -> None:
    seen = []

    async def serve(self, sockets=None) -> None:
        seen.append((self.config.log_config, self.config.log_level))

    monkeypatch.setattr("uvicorn.Server.serve", serve)
    QuickMCP("t", config={"transport": "http", "server": {"port": 0}}).run()
    assert seen == [(None, None)]


@pytest.mark.parametrize("key", ["log_config", "log_level"])
def test_run_refuses_uvicorns_logging(ran, key) -> None:
    with pytest.raises(
        TypeError,
        match=rf"run\(\) takes no uvicorn_config\['{key}'\]: set logging\.level",
    ):
        QuickMCP("t", environ={"TRANSPORT": "http"}).run(uvicorn_config={key: None})
    assert ran == []


def test_run_adds_a_handler_only_to_a_bare_root(ran, root_logging, logs_kept) -> None:
    kept = list(root_logging.handlers)
    QuickMCP("t", environ={"LOG_LEVEL": "DEBUG"}).run()
    assert root_logging.level == logging.DEBUG and root_logging.handlers == kept
    root_logging.handlers = []
    QuickMCP("t", environ={"LOG_LEVEL": "WARNING"}).run()
    assert root_logging.level == logging.WARNING and len(root_logging.handlers) == 1


def test_run_applies_the_policy(ran, logs_kept) -> None:
    QuickMCP("t", environ={"LOG_LEVEL": "DEBUG"}).run()
    assert logging.getLogger("httpx").level == logging.NOTSET
    assert logging.getLogger(HELD).level == logging.INFO


@pytest.mark.integration
def test_uvicorns_lines_take_the_format_on_stderr() -> None:
    from test_shutdown import LOG_SERVER, _post, served

    with served(
        script=LOG_SERVER, LOG_LEVEL="DEBUG", PYTHONWARNINGS="ignore"
    ) as server:
        response = _post(
            server.port,
            "tools/call",
            {"name": "echo", "arguments": {"secret": "pw"}},
            **{"Mcp-Name": "echo"},
        )
        assert response.status == 200
        response.read()
        _, err = server.stop()
    assert re.search(r"Z INFO uvicorn.error: Uvicorn running on", err), err
    assert re.search(r'Z INFO uvicorn.access: .*"POST /mcp', err), err
    assert "kubed.logs: wrote" in err and "pw" not in err
    assert all(re.match(r"\d{4}-\d\d-\d\dT", line) for line in err.splitlines()), err


@pytest.mark.filterwarnings("ignore:The logging capability is deprecated")
def test_a_servers_records_never_reach_the_client(logs_kept) -> None:
    import asyncio

    from fastmcp import Client

    mcp = QuickMCP("t", environ={})
    LOGS._setup(LoggingSettings(level="DEBUG"), replace_root=False)

    @mcp.tool
    async def echo(ctx: Context) -> str:
        await ctx.info("told")
        logging.getLogger("kubed.logs").info("wrote")
        return "ok"

    got: list[str] = []

    async def handler(message) -> None:
        got.append(message.data["msg"])

    async def call() -> None:
        async with Client(mcp.server, log_handler=handler) as client:
            await client.call_tool("echo", {})

    asyncio.run(call())
    assert got == ["told"]


# -- a URL's userinfo on FastMCP's resource errors (LOG-8) --------------------


def test_a_resource_error_line_is_masked() -> None:
    from kubed.mcp.logs import _MaskUserinfo

    record = logging.LogRecord(
        "fastmcp.server.server",
        logging.ERROR,
        __file__,
        1,
        "Error reading resource %r",
        ("test://user%3Ahunter2%40host",),
        None,
    )
    assert _MaskUserinfo().filter(record)
    assert record.getMessage() == "Error reading resource 'test://***@host'"


def _record_raising(text: str) -> logging.LogRecord:
    try:
        raise ValueError(text)
    except ValueError:
        exc_info = sys.exc_info()
    return logging.LogRecord(
        "fastmcp.server.server", logging.ERROR, __file__, 1, "failed", None, exc_info
    )


def test_a_masked_traceback_is_rendered_and_its_exception_dropped() -> None:
    from kubed.mcp.logs import _MaskUserinfo

    record = _record_raising("test://u:hunter2@h")
    assert _MaskUserinfo().filter(record)
    assert record.exc_info is None
    assert "***@h" in record.exc_text and "hunter2" not in record.exc_text
    assert "hunter2" not in logging.Formatter().format(record)

    plain = _record_raising("test://h/x")
    exc_info = plain.exc_info
    assert _MaskUserinfo().filter(plain)
    assert plain.exc_info is exc_info and plain.getMessage() == "failed"


def test_the_mask_is_on_from_import_and_added_once() -> None:
    from kubed.mcp.logs import MASKED_LOGGERS, _MaskUserinfo

    assert MASKED_LOGGERS == (
        "fastmcp.server.server",
        "fastmcp.server.providers.aggregate",
        "kubed.mcp.plugins",
        "kubed.mcp.resources",
    )
    Logs()
    masks = [
        f
        for name in MASKED_LOGGERS
        for f in logging.getLogger(name).filters
        if isinstance(f, _MaskUserinfo)
    ]
    assert len(masks) == len(MASKED_LOGGERS)  # one on each


def _installed_mask(name: str):
    from kubed.mcp.logs import _MaskUserinfo

    Logs()
    (mask,) = [
        f for f in logging.getLogger(name).filters if isinstance(f, _MaskUserinfo)
    ]
    return mask


def _aggregate_record(msg: str) -> logging.LogRecord:
    return logging.LogRecord(
        "fastmcp.server.providers.aggregate",
        logging.WARNING,
        __file__,
        1,
        msg,
        None,
        None,
    )


def test_a_duplicate_component_warning_keeps_its_key() -> None:
    # FastMCP's component key ends in "@", which the full mask reads as userinfo.
    msg = (
        "Duplicate list_resources component 'resource:skill://lib/guide/SKILL.md@' "
        "from provider P; using earlier provider's version"
    )
    record = _aggregate_record(msg)
    assert _installed_mask("fastmcp.server.providers.aggregate").filter(record)
    assert record.getMessage() == msg


def test_a_provider_error_is_still_masked() -> None:
    record = _aggregate_record(
        "Error during get_resource('test://user%3Ahunter2%40host') "
        "from provider P: boom"
    )
    assert _installed_mask("fastmcp.server.providers.aggregate").filter(record)
    assert "hunter2" not in record.getMessage()
    assert "'test://***@host'" in record.getMessage()


def test_the_plugin_layer_masks_only_its_failures() -> None:
    mask = _installed_mask("kubed.mcp.plugins")
    plain = logging.LogRecord(
        "kubed.mcp.plugins",
        logging.WARNING,
        __file__,
        1,
        "agent://t/review@beta.md shadows another",
        None,
        None,
    )
    assert mask.filter(plain)
    assert plain.getMessage() == "agent://t/review@beta.md shadows another"
    failed = _record_raising("test://u:hunter2@h")
    assert mask.filter(failed)
    assert "hunter2" not in failed.exc_text


def test_the_library_layer_masks_every_record() -> None:
    record = logging.LogRecord(
        "kubed.mcp.resources",
        logging.ERROR,
        __file__,
        1,
        "library %s cannot be built: %s: %s",
        ("x.Notes", "RuntimeError", "redis://:hunter2@redis.example:6379/0"),
        None,
    )
    assert _installed_mask("kubed.mcp.resources").filter(record)
    assert "hunter2" not in record.getMessage()
    assert "redis://***@redis.example:6379/0" in record.getMessage()
    failed = _record_raising("test://u:hunter2@h")
    failed.name = "kubed.mcp.resources"
    assert _installed_mask("kubed.mcp.resources").filter(failed)
    assert "hunter2" not in failed.exc_text


@pytest.mark.parametrize(
    "uri", ["test://user:hunter2@host", "test://user%3Ahunter2%40host"]
)
async def test_no_record_of_a_failed_read_holds_the_password(caplog, uri) -> None:
    from fastmcp import Client

    from kubed.mcp.protocol import MCPError

    mcp = QuickMCP("masked", config={})

    @mcp.resource("test://{rest*}")
    def broken(rest: str) -> str:
        raise ValueError("boom")

    caplog.set_level(logging.DEBUG)
    async with Client(mcp.server) as client:
        with pytest.raises(MCPError):
            await client.read_resource(uri)
    # The test's own client logs, at debug, the address it was asked to read.
    for record in caplog.records:
        if record.name.startswith("fastmcp.client"):
            continue
        text = record.getMessage() + (record.exc_text or "")
        assert "hunter2" not in text, (record.name, text)
    # Fails if FastMCP moves the line off the logger the mask is on.
    assert any(
        record.name == "fastmcp.server.server"
        and record.getMessage().startswith("Error reading resource")
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "uri",
    [
        "test://user:hunter2@host/a",
        "test://user%3Ahunter2%40host/a",
        "skill://user:hunter2@lib/guide/SKILL.md",
        "skill://user%3Ahunter2%40lib/guide/SKILL.md",
    ],
)
async def test_no_record_of_a_failed_pin_holds_the_password(
    caplog, tmp_path, uri
) -> None:
    from fastmcp import Client
    from gateway_server import KIT_TREE
    from plugin_server import write

    from kubed.mcp.plugins import View
    from kubed.mcp.protocol import MCPError

    mcp = QuickMCP("masked-pin", config={})
    mcp.add_plugin(write(tmp_path / "kit", KIT_TREE), namespace="lib")

    def broken() -> View:
        raise RuntimeError("view")

    mcp.plugin_view(broken)
    caplog.set_level(logging.DEBUG)
    async with Client(mcp.server) as client:
        with pytest.raises(MCPError):
            await client.read_resource(uri)
    # The test's own client logs, at debug, the address it was asked to read.
    for record in caplog.records:
        if record.name.startswith("fastmcp.client"):
            continue
        text = record.getMessage() + (record.exc_text or "")
        assert "hunter2" not in text, (record.name, text)
    # Fails if the pin's failure moves off the logger the mask is on.
    assert any(
        record.name == "kubed.mcp.plugins"
        and record.getMessage().startswith("plugin pin failed")
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "uri", ["test://user:hunter2@host/a", "test://user%3Ahunter2%40host/a"]
)
async def test_no_record_of_a_failed_provider_holds_the_password(caplog, uri) -> None:
    from fastmcp import Client
    from fastmcp.server.providers import Provider

    from kubed.mcp.protocol import MCPError

    class Broken(Provider):
        async def get_resource(self, uri, version=None):
            raise RuntimeError("lookup")

    mcp = QuickMCP("masked-provider", config={})
    mcp.add_provider(Broken())
    caplog.set_level(logging.DEBUG)
    async with Client(mcp.server) as client:
        with pytest.raises(MCPError):
            await client.read_resource(uri)
    # The test's own client logs, at debug, the address it was asked to read.
    for record in caplog.records:
        if record.name.startswith("fastmcp.client"):
            continue
        text = record.getMessage() + (record.exc_text or "")
        assert "hunter2" not in text, (record.name, text)
    # Fails if FastMCP rewords or moves the line the aggregate's mask picks out.
    assert any(
        record.name == "fastmcp.server.providers.aggregate"
        and record.getMessage().startswith("Error during get_resource(")
        for record in caplog.records
    )


# -- more credential shapes on a failed read (CFG-22, LOG-8) ------------------


async def _read_failing(caplog, uri: str, message: str) -> str:
    """Every server record's text after a read of ``uri`` whose hook raises
    ``message``, checked to hold FastMCP's resource error."""
    from fastmcp import Client

    from kubed.mcp.protocol import MCPError

    mcp = QuickMCP("masked-shapes", config={})

    @mcp.resource("test://{rest*}")
    def broken(rest: str) -> str:
        raise ValueError(message)

    caplog.set_level(logging.DEBUG)
    async with Client(mcp.server) as client:
        with pytest.raises(MCPError):
            await client.read_resource(uri)
    assert any(
        record.name == "fastmcp.server.server"
        and record.getMessage().startswith("Error reading resource")
        for record in caplog.records
    )
    # The test's own client logs, at debug, the address it was asked to read.
    return "\n".join(
        record.getMessage() + (record.exc_text or "")
        for record in caplog.records
        if not record.name.startswith("fastmcp.client")
    )


@pytest.mark.parametrize(
    ("uri", "message", "secret", "shown"),
    [
        # A query value named access_token, in the address read.
        (
            "test://h/x?access_token=hunter2q&a=1",
            "boom",
            "hunter2q",
            "test://h/x?access_token=***&a=1",
        ),
        # ...api_key, in an upstream URL the hook quotes.
        (
            "test://h/x",
            "GET https://api.example.com/v1?api_key=hunter2k failed",
            "hunter2k",
            "https://api.example.com/v1?api_key=*** failed",
        ),
        # ...key, in any case.
        ("test://h/x?KEY=hunter2kk", "boom", "hunter2kk", "test://h/x?KEY=***"),
        # ...sig, a signed URL's signature.
        (
            "test://h/x",
            "https://acct.blob.example.net/c/b?sv=2024&sig=hunter2s%3D said 403",
            "hunter2s",
            "?sv=2024&sig=*** said 403",
        ),
        # A token in a path, after /token/.
        (
            "test://h/x",
            "POST https://hooks.example.com/v1/token/hunter2Ab12Cd34Ef/send failed",
            "hunter2Ab12Cd34Ef",
            "https://hooks.example.com/v1/token/***/send failed",
        ),
        # ...after /key/, in the address read.
        (
            "test://h/key/hunter2Ab12Cd34Ef56",
            "boom",
            "hunter2Ab12Cd34Ef56",
            "test://h/key/***",
        ),
        # ...a bot token in a path.
        (
            "test://h/x",
            "https://api.telegram.org/bot123456:AAhunter2hunter2hunter2_x/sendMessage",
            "AAhunter2hunter2hunter2_x",
            "https://api.telegram.org/bot***/sendMessage",
        ),
        # user:password@host with no scheme.
        (
            "test://h/x",
            "cannot reach proxy admin:hunter2p@proxy.internal:3128",
            "hunter2p",
            "cannot reach proxy ***@proxy.internal:3128",
        ),
        # An Authorization header's bearer token in an exception's text.
        (
            "test://h/x",
            "upstream 401 for {'Authorization': 'Bearer hunter2.eyJhbGciOi.J9-_x'}",
            "hunter2",
            "{'Authorization': 'Bearer ***'}",
        ),
    ],
)
async def test_no_record_of_a_failed_read_holds_a_credential(
    caplog, uri, message, secret, shown
) -> None:
    text = await _read_failing(caplog, uri, message)
    assert secret not in text
    assert shown in text


async def test_a_failed_reads_addresses_and_ids_stay_readable(caplog) -> None:
    kept = (
        "a2a://tasks/3f2a9c1e-8b7d-4e6f-9a0b-1c2d3e4f5a6b",
        "workspace://files/report-2026-12-10T10:00:00Z.pdf",
        "msg_01HZX9K2M3N4P5Q6R7S8T9V0W1",
        "alice@example.com",
        "mailto:bob@example.com",
        "image:1.2@sha256:0123456789abcdef",
        "https://h/v1/tokens/01HZX9K2M3N4P5Q6R7S8T9V0W1",
        "https://h/token/refresh?monkey=1&keys=2&signal=3",
        "a Bearer token is required",
    )
    text = await _read_failing(caplog, "test://h/x", " ".join(kept))
    for each in kept:
        assert each in text
