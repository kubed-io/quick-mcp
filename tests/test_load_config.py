"""``load_config()``: a server's config, loaded before the server is built."""

from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager

import pytest
from fastmcp import Client
from pydantic import BaseModel

import kubed.mcp._config
from kubed.mcp import (
    Component,
    Config,
    ConfigError,
    Field,
    LoadedConfig,
    QuickMCP,
    ServerSettings,
    Source,
    StoreSettings,
    config,
    load_config,
)

pytestmark = pytest.mark.unit

CACHE_HOST = "cache.example.com"


@config()
class Root(Config):
    name: str = Field("kb", env="KB_NAME")
    title: str = "t"


@config("cache")
class Cache(Config):
    url: str = Field("mem://", env="CACHE_URL", arg="--cache-url")


class Keeper(Component):
    section = Cache

    def __init__(self) -> None:
        self.registered: list = []

    def register(self, mcp: QuickMCP, section: BaseModel | None) -> None:
        self.registered.append((mcp, section))


def to_one(c: Config) -> BaseModel:
    return ServerSettings(port=1)


def every_source(f):
    return {
        "sections": [Root],
        "components": [Keeper()],
        "argv": ["--cache-url", "s://"],
        "environ": {"CONFIG_FILE": str(f), "KB_NAME": "env"},
        "hooks": {"server": to_one},
    }


# -- the loader


def test_load_config_gives_the_config_and_its_sources() -> None:
    loaded = load_config(
        sections=[Root],
        components=[Keeper()],
        environ={"KB_NAME": "env"},
        argv=["--cache-url", "s://"],
    )
    assert (loaded.config.name, loaded.config.cache.url) == ("env", "s://")
    assert loaded.sources["name"] == Source("env", "KB_NAME")
    assert loaded.sources["cache.url"] == Source("arg", "--cache-url")
    assert loaded.sources["server.port"] == Source("default")


def test_load_config_takes_hooks_and_values_in_code() -> None:
    hooked = load_config(hooks={"server": to_one}, environ={})
    assert hooked.sources["server.port"] == Source("hook")
    assert load_config(sections=[Root], config={"name": "c"}).sources["name"] == Source(
        "code"
    )


def test_load_config_logs_nothing(caplog) -> None:
    with caplog.at_level(logging.DEBUG):
        load_config(environ={"PORT": "9000"})
    assert not [r for r in caplog.records if r.name.startswith("kubed.mcp")]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"components": [Keeper], "environ": {}},
        {"components": Keeper(), "environ": {}},
        {"config": {}, "argv": []},
        {"environ": {"PORT": "x"}},
        {"hooks": {"nope": to_one}, "environ": {}},
    ],
)
def test_load_config_refuses_what_quick_mcp_refuses(kwargs) -> None:
    with pytest.raises((TypeError, ValueError)) as by_server:
        QuickMCP("t", **kwargs)
    with pytest.raises(type(by_server.value)) as by_loader:
        load_config(**kwargs)
    assert str(by_loader.value) == str(by_server.value)


def test_a_loaded_config_is_read_only() -> None:
    loaded = load_config(sections=[Root], environ={})
    with pytest.raises(AttributeError):
        loaded.config = None
    with pytest.raises(AttributeError):
        loaded.extra = 1
    with pytest.raises(TypeError):
        loaded.sources["name"] = Source("code")


# -- a server from a load


def lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "kubed.mcp.config"]


async def test_a_load_passed_in_is_the_load_quick_mcp_does(tmp_path, caplog) -> None:
    f = tmp_path / "c.yaml"
    f.write_text("title: from-file\n")
    with caplog.at_level(logging.INFO, logger="kubed.mcp.config"):
        inside = QuickMCP("t", **every_source(f))
        outside = QuickMCP("t", loaded=load_config(**every_source(f)))
        assert lines(caplog) == []  # nothing at load or construction
        for mcp in (inside, outside):
            async with Client(mcp.server):
                pass
    assert outside.config.model_dump() == inside.config.model_dump()
    assert dict(outside.config_sources) == dict(inside.config_sources)
    paths = ("title", "name", "cache.url", "server.port", "delivery.via")
    assert [outside.config_sources[p] for p in paths] == [
        Source("file", str(f)),
        Source("env", "KB_NAME"),
        Source("arg", "--cache-url"),
        Source("hook"),
        Source("default"),
    ]
    first, second = lines(caplog)
    assert first == second


def test_a_server_built_from_a_load_reads_no_source_again(
    tmp_path, monkeypatch
) -> None:
    f = tmp_path / "c.yaml"
    f.write_text("title: from-file\n")
    environ = {"CONFIG_FILE": str(f), "CACHE_URL": "env://"}
    keeper = Keeper()
    loaded = load_config(sections=[Root], components=[keeper], environ=environ)
    f.unlink()
    environ["CACHE_URL"] = "changed://"

    def boom(*args, **kwargs):
        raise AssertionError("read again")

    for name in ("_load", "_compose", "_read_file", "_read_env", "_read_argv"):
        monkeypatch.setattr(kubed.mcp._config, name, boom)
    mcp = QuickMCP("t", loaded=loaded)
    assert mcp.config is loaded.config and mcp.config_sources is loaded.sources
    assert (mcp.config.title, mcp.config.cache.url) == ("from-file", "env://")
    assert keeper.registered == [(mcp, loaded.config.cache)]


@pytest.mark.parametrize(
    "given, names",
    [
        ({"sections": []}, "sections="),
        ({"components": []}, "components="),
        ({"hooks": {}}, "hooks="),
        ({"config": {}}, "config="),
        ({"argv": []}, "argv="),
        ({"environ": {}}, "environ="),
        (
            {"environ": {}, "sections": [Root], "argv": ["--port", "1"]},
            "sections=, argv=, environ=",
        ),
    ],
)
def test_loaded_takes_no_other_config_argument(given, names) -> None:
    loaded = load_config(environ={})
    message = (
        rf"^loaded= is already loaded: pass {re.escape(names)} "
        r"to load_config\(\) \(or to Cli\(\.\.\.\)\), not with loaded=$"
    )
    with pytest.raises(TypeError, match=message):
        QuickMCP("t", loaded=loaded, **given)


@pytest.mark.parametrize(
    "bad, what",
    [
        (object(), "an instance of object"),
        (LoadedConfig, "the class LoadedConfig"),
        ({"port": 1}, "an instance of dict"),
    ],
)
def test_loaded_takes_only_what_load_config_returns(bad, what) -> None:
    message = rf"^loaded= takes what load_config\(\) returns, got {what}$"
    with pytest.raises(TypeError, match=message):
        QuickMCP("t", loaded=bad)
    # and the private _Loaded inside one is refused too:
    with pytest.raises(TypeError, match=r"got an instance of _Loaded"):
        QuickMCP("t", loaded=load_config(environ={})._loaded)


async def test_fastmcp_options_go_through_beside_loaded() -> None:
    entered: list[str] = []

    @asynccontextmanager
    async def lifespan(server):
        entered.append("lifespan")
        yield {}

    loaded = load_config(environ={})
    mcp = QuickMCP(
        "t", loaded=loaded, instructions="hi", lifespan=lifespan, header_prefix="Kb"
    )
    assert mcp.server.instructions == "hi"
    async with Client(mcp.server):
        pass
    assert entered == ["lifespan"]


async def test_the_lifespan_runs_inside_the_components() -> None:
    events: list[str] = []

    class Recorder(Component):
        async def start(self, section: BaseModel | None) -> None:
            events.append("start")

        async def stop(self) -> None:
            events.append("stop")

    @asynccontextmanager
    async def lifespan(server):
        events.append("lifespan")
        yield {}
        events.append("lifespan exit")

    loaded = load_config(components=[Recorder()], environ={})
    mcp = QuickMCP("t", loaded=loaded, lifespan=lifespan)
    async with Client(mcp.server):
        pass
    assert events == ["start", "lifespan", "lifespan exit", "stop"]


def test_a_load_builds_one_server() -> None:
    keeper = Keeper()
    loaded = load_config(components=[keeper], environ={})
    refused = (
        r"^loaded= is already loaded: pass environ= to load_config\(\) "
        r"\(or to Cli\(\.\.\.\)\), not with loaded=$"
    )
    # refused: doesn't claim the load
    with pytest.raises(TypeError, match=refused):
        QuickMCP("refused", loaded=loaded, environ={})
    a = QuickMCP("a", loaded=loaded)
    message = (
        r"^loaded= builds one server, and this one already built a server: "
        r"call load_config\(\) again for another$"
    )
    with pytest.raises(TypeError, match=message):
        QuickMCP("b", loaded=loaded)
    assert [m for m, _ in keeper.registered] == [a]


def test_quick_mcp_takes_none_for_sections_and_components() -> None:
    mcp = QuickMCP("t", sections=None, components=None, environ={})
    assert isinstance(mcp.config.server, ServerSettings)


def test_a_register_that_raises_leaves_the_load_claimed() -> None:
    class Boom(Component):
        def register(self, mcp: QuickMCP, section: BaseModel | None) -> None:
            raise RuntimeError("boom")

    loaded = load_config(components=[Boom()], environ={})
    with pytest.raises(RuntimeError, match="boom"):
        QuickMCP("a", loaded=loaded)
    message = (
        r"^loaded= builds one server, and this one already built a server: "
        r"call load_config\(\) again for another$"
    )
    with pytest.raises(TypeError, match=message):
        QuickMCP("b", loaded=loaded)


def test_a_refused_header_prefix_leaves_the_load_unbuilt() -> None:
    loaded = load_config(environ={})
    with pytest.raises(ValueError, match="header-name token"):
        QuickMCP("t", loaded=loaded, header_prefix="bad prefix")
    assert QuickMCP("t", loaded=loaded).config is loaded.config


@pytest.mark.parametrize(
    ("name", "replacement"),
    [
        (
            "STORE_URL",
            "set store.engine (STORE_ENGINE) and the redis section (REDIS_*)",
        ),
        ("TASKS_URL", "the tasks run on the store's engine (STORE_ENGINE, REDIS_*)"),
        ("TASKS_NAME", "Docket is named <store prefix>-tasks (STORE_PREFIX)"),
        ("TASKS_CONCURRENCY", "pass TasksComponent(concurrency=...) in code"),
        ("TASKS_CHECK_INTERVAL", "pass TasksComponent(check_interval=...) in code"),
        ("TASKS_EXECUTION_TTL", "pass TasksComponent(execution_ttl=...) in code"),
        ("TASKS_ENCRYPTION_KEY", "pass TasksComponent(encryption_key=...) in code"),
        ("OPENAPI_ENABLED", "set server.openapi (OPENAPI)"),
        ("OPENAPI_TITLE", "the document's title is the server's name"),
        (
            "OPENAPI_DESCRIPTION",
            "the document's description is the distribution's summary",
        ),
        ("OPENAPI_SERVERS", "call mcp.openapi_servers(...) in code"),
        (
            "HEALTH_READY_TIMEOUT",
            "pass HealthComponent(ready_timeout=...) in components=",
        ),
        ("HEALTH_READY_TTL", "pass HealthComponent(ready_ttl=...) in components="),
    ],
)
def test_a_removed_variable_fails_the_load_naming_its_replacement(
    name: str, replacement: str
) -> None:  # CFG-21
    with pytest.raises(ConfigError) as raised:
        load_config(environ={name: "1"})
    line = f"  the environment (env {name}): no item reads it any more; {replacement}"
    assert line in str(raised.value)


def test_every_removed_variable_is_reported_together() -> None:  # CFG-21
    with pytest.raises(ConfigError) as raised:
        load_config(environ={"STORE_URL": "1", "TASKS_NAME": "n", "PORT": "x"})
    text = str(raised.value)
    store = text.index("(env STORE_URL)")
    tasks = text.index("(env TASKS_NAME)")
    port = text.index("server.port (env PORT)")
    assert store < tasks < port


def test_a_removed_variable_never_shows_its_value() -> None:  # Review Focus 5
    with pytest.raises(ConfigError) as raised:
        load_config(
            environ={
                "TASKS_ENCRYPTION_KEY": "s3cret",
                "STORE_URL": f"redis://u:s3cret@{CACHE_HOST}:6379/0",
            }
        )
    text = str(raised.value)
    assert "TASKS_ENCRYPTION_KEY" in text
    assert "s3cret" not in text
    assert CACHE_HOST not in text


def test_a_removed_openapi_variable_never_shows_its_value() -> None:  # CFG-21
    with pytest.raises(ConfigError) as raised:
        load_config(
            environ={
                "OPENAPI_SERVERS": f'[{{"url": "https://{CACHE_HOST}/api"}}]',
                "OPENAPI_TITLE": "Secret title",
            }
        )
    text = str(raised.value)
    assert "(env OPENAPI_SERVERS)" in text
    assert "(env OPENAPI_TITLE)" in text
    assert CACHE_HOST not in text
    assert "Secret title" not in text


def test_the_openapi_switch_is_read_not_refused() -> None:  # CFG-21
    assert load_config(environ={"OPENAPI": "false"}).config.server.openapi is False


@pytest.mark.parametrize(
    "environ",
    [
        {"STORE_URL": ""},
        {"STORE_URL": "  "},
        {"TASKS_OTHER": "1", "OPENAPI_OTHER": "t"},
    ],
)
def test_a_blank_or_unrelated_variable_is_ignored(environ: dict[str, str]) -> None:
    load_config(environ=environ)  # Review Focus 4


def test_a_removed_name_a_server_still_declares_is_read() -> None:
    @config("legacy")
    class Legacy(Config):
        url: str | None = Field(None, env="TASKS_URL")

    loaded = load_config(sections=[Legacy], environ={"TASKS_URL": "x"})
    assert loaded.config.legacy.url == "x"


def test_a_removed_name_a_hooked_section_declares_is_still_refused() -> None:
    @config("store")
    class S(StoreSettings):
        url: str | None = Field(None, env="STORE_URL")

    with pytest.raises(ConfigError) as raised:
        QuickMCP(
            "t",
            sections=[S],
            hooks={"store": lambda c: S()},
            environ={"STORE_URL": "redis://x"},
        )
    text = str(raised.value)
    assert (
        "  the environment (env STORE_URL): no item reads it any more; "
        "set store.engine (STORE_ENGINE) and the redis section (REDIS_*)"
    ) in text.splitlines()
    assert "redis://x" not in text


def test_a_config_in_code_checks_no_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORE_URL", "x")
    load_config(config={})
