"""The ``store`` built-in: its section, its singleton and its start."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import time
from uuid import uuid4

import anyio
import pytest
from fastmcp import Client
from starlette.testclient import TestClient

from kubed.mcp import ConfigError, Inject, QuickMCP, config_schema
from kubed.mcp._builtins import StoreSettings, _StoreComponent
from kubed.mcp.bus import Bus
from kubed.mcp.entrypoints import Implementations
from kubed.mcp.health import HealthComponent
from kubed.mcp.queue import Inbox
from kubed.mcp.redis import Redis
from kubed.mcp.store import (
    STORES,
    Engine,
    MemoryEngine,
    RedisEngine,
    Store,
    StoreUnavailable,
)

pytestmark = pytest.mark.unit

HOST = "127.0.0.1"
SECRET = "u:s3cret@cache.example.com"


def _found(error: BaseException, kind: type[BaseException]) -> BaseException:
    """The ``kind`` in ``error``'s cause, context and exception groups."""
    seen: set[int] = set()
    todo = [error]
    while todo:
        each = todo.pop()
        if id(each) in seen:
            continue
        seen.add(id(each))
        if isinstance(each, kind):
            return each
        todo += [e for e in (each.__cause__, each.__context__) if e is not None]
        todo += list(getattr(each, "exceptions", ()))
    raise AssertionError(f"no {kind.__name__} in {error!r}")


class _Fake(MemoryEngine):
    """An added engine that takes the ``Redis`` resource by its annotation."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis


class _Spy(MemoryEngine):
    """A memory engine under another name: not remote, so never pinged."""


class _UnpingedRedis(RedisEngine):
    """The redis engine, not remote: built on the ``Redis`` resource, never pinged."""

    remote = False


def test_every_server_has_a_store_section_at_its_defaults():
    mcp = QuickMCP("t", environ={})
    assert mcp.config.store.engine == "memory"
    assert mcp.config.store.prefix is None
    schema = config_schema()
    assert "store" in schema["properties"]
    assert "url" not in schema["$defs"]["StoreSettings"]["properties"]


def test_an_unknown_engine_is_a_load_error(tmp_path):  # STO-16, Review Focus 2
    path = tmp_path / "c.yaml"
    path.write_text("store: {engine: nope}\n")
    for kwargs, where in (
        ({"environ": {"STORE_ENGINE": "nope"}}, "store.engine (env STORE_ENGINE)"),
        (
            {"environ": {}, "argv": ["--store-engine", "nope"]},
            "store.engine (arg --store-engine)",
        ),
        ({"environ": {"CONFIG_FILE": str(path)}}, f"store.engine (file {path})"),
    ):
        with pytest.raises(ConfigError) as raised:
            QuickMCP("t", **kwargs)
        text = str(raised.value)
        assert where in text
        assert "unknown engine 'nope'; use memory or redis" in text
    with pytest.raises(ConfigError) as raised:
        QuickMCP("t", environ={"STORE_ENGINE": "Redis"})
    assert "unknown engine 'Redis'; use memory or redis" in str(raised.value)


def test_the_store_url_is_gone():  # STO-15, Review Focus 5
    with pytest.raises(ConfigError, match=r"store\.url"):
        QuickMCP("t", config={"store": {"url": "redis://x"}})
    with pytest.raises(ConfigError) as raised:
        QuickMCP("t", environ={"STORE_URL": "redis://x"})
    assert (
        "  the environment (env STORE_URL): no item reads it any more; "
        "set store.engine (STORE_ENGINE) and the redis section (REDIS_*)"
    ) in str(raised.value)
    assert "redis://x" not in str(raised.value)
    mcp = QuickMCP("t", environ={})
    assert mcp.config.store.engine == "memory"
    assert not [k for k in mcp.config_sources if k.startswith("store.url")]
    with pytest.raises(ConfigError) as raised:
        QuickMCP("t", environ={"STORE_ENGINE": "redis://"})
    assert "unknown engine 'redis://'; use memory or redis" in str(raised.value)


async def test_the_redis_engine_uses_the_redis_resource():  # STO-17
    mcp = QuickMCP("t", environ={"STORE_ENGINE": "redis"})
    engines = await mcp.resolve(Implementations[Engine])
    engine = await engines.load("redis")
    redis = await mcp.resolve(Redis)
    try:
        assert type(engine) is RedisEngine
        assert await engine.client() is await redis.client()
        assert await engine.subscriber() is await redis.subscriber()
        assert engine.where == redis.address
    finally:
        await redis.aclose()


async def test_an_added_engine_takes_what_it_needs_by_annotation():  # ENT-13, ENT-1
    with STORES.add("mc", _Fake):
        mcp = QuickMCP("t", environ={"STORE_ENGINE": "mc"})

        @mcp.tool
        async def which(store: Inject[Store], redis: Inject[Redis]) -> list[bool]:
            return [store._engine.redis is redis, type(store._engine) is _Fake]

        async with Client(mcp.server) as client:
            assert (await client.call_tool("which", {})).data == [True, True]


def test_a_servers_own_store_engine_says_to_hook_the_built_in():
    from kubed.mcp import Config, Field, config

    @config()
    class Root(Config):
        engine: str = Field("x", doc="Mine.", env="STORE_ENGINE")

    with pytest.raises(ValueError) as raised:
        QuickMCP("t", sections=[Root], environ={})
    assert str(raised.value) == (
        "The env var 'STORE_ENGINE' is declared by both engine and store.engine"
        "; to keep your own, hook the built-in: hooks={'store': ...}"
    )


@pytest.mark.parametrize("prefix", [None, "p"])
async def test_a_tool_gets_the_servers_store(store_environ, prefix):
    name = f"t{uuid4().hex[:12]}"
    environ = store_environ | ({"STORE_PREFIX": prefix} if prefix else {})
    mcp = QuickMCP(name, environ=environ)

    @mcp.tool
    async def remember(store: Inject[Store]) -> dict:
        await store.put("k", [1])
        try:
            return {"id": id(store), "key": store._full("k")}
        finally:
            await store.delete("k")

    async with Client(mcp.server) as client:
        first = (await client.call_tool("remember", {})).data
        second = (await client.call_tool("remember", {})).data
    assert first["id"] == second["id"]
    assert first["key"] == f"{prefix or name}:k"


async def test_a_server_that_never_asks_opens_nothing(monkeypatch):
    calls: list[str] = []

    real_client, real_enter, real_init = (
        MemoryEngine.client,
        Store.__aenter__,
        Store.__init__,
    )

    async def client(self):
        calls.append("client")
        return await real_client(self)

    async def enter(self):
        calls.append("enter")
        return await real_enter(self)

    def init(self, *args, **kwargs):
        calls.append("init")
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(MemoryEngine, "client", client)
    monkeypatch.setattr(Store, "__aenter__", enter)
    monkeypatch.setattr(Store, "__init__", init)
    mcp = QuickMCP("t", environ={})
    async with Client(mcp.server):
        pass
    assert calls == []

    code = (
        "import asyncio, sys\n"
        "from fastmcp import Client\n"
        "from kubed.mcp import QuickMCP\n"
        "async def main():\n"
        "    mcp = QuickMCP('t')\n"
        "    async with Client(mcp.server):\n"
        "        pass\n"
        "asyncio.run(main())\n"
        "bad = [m for m in ('burner_redis', 'redis') if m in sys.modules]\n"
        "assert not bad, bad"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True
    )
    assert out.returncode == 0, out.stderr


async def test_a_redis_store_is_pinged_at_start(
    engine_name, store_environ, monkeypatch
):
    if engine_name == "memory":
        pytest.skip("memory is not pinged")
    entered: list[str] = []
    real_enter = Store.__aenter__

    async def enter(self):
        entered.append("enter")
        return await real_enter(self)

    monkeypatch.setattr(Store, "__aenter__", enter)
    mcp = QuickMCP(f"t{uuid4().hex[:12]}", environ=store_environ)
    async with Client(mcp.server):
        assert entered == ["enter"]


async def test_an_unreachable_redis_fails_the_boot_naming_host_and_port_only(
    caplog,
):  # STO-18, Review Focus 4
    mcp = QuickMCP(
        "t",
        environ={
            "STORE_ENGINE": "redis",
            "REDIS_HOST": HOST,
            "REDIS_PORT": "1",
            "REDIS_USERNAME": "u",
            "REDIS_PASSWORD": "s3cret",
        },
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(BaseException) as caught:
        async with Client(mcp.server):
            pass
    error = _found(caught.value, StoreUnavailable)
    assert str(error) == f"the store at {HOST}:1 can't be reached: ConnectionError"
    assert error.__cause__ is None
    assert error.__suppress_context__ is True
    assert "s3cret" not in str(error) and "s3cret" not in caplog.text


async def test_a_refused_credential_fails_the_boot(engine_name, store_environ, caplog):
    if engine_name == "memory":
        pytest.skip("memory takes no credential")
    host, port = store_environ["REDIS_HOST"], store_environ["REDIS_PORT"]
    environ = store_environ | {"REDIS_USERNAME": "nobody", "REDIS_PASSWORD": "s3cret"}
    mcp = QuickMCP(f"t{uuid4().hex[:12]}", environ=environ)
    with caplog.at_level(logging.DEBUG), pytest.raises(BaseException) as caught:
        async with Client(mcp.server):
            pass
    error = _found(caught.value, StoreUnavailable)
    assert str(error).startswith(f"the store at {host}:{port} can't be reached: ")
    assert "s3cret" not in str(error) and "s3cret" not in caplog.text


async def test_a_lost_connection_is_store_unavailable(store, monkeypatch):
    if not store._engine.remote:
        pytest.skip("memory has no connection to lose")
    from redis.exceptions import ConnectionError

    async def lost(*args, **kwargs):
        raise ConnectionError("pw")

    monkeypatch.setattr(await store._conn(), "get", lost)
    with pytest.raises(StoreUnavailable) as raised:
        await store.get("k")
    assert "pw" not in str(raised.value)


async def test_the_start_line_names_the_store(caplog):  # STO-20
    def lines() -> list[tuple[int, str]]:
        return [
            (r.levelno, r.getMessage())
            for r in caplog.records
            if r.name == "kubed.mcp.store" and r.levelno >= logging.INFO
        ]

    with caplog.at_level(logging.INFO):
        async with Client(QuickMCP("t", environ={}).server):
            pass
    assert lines() == [(logging.INFO, "store: memory, prefix t")]
    assert not [r for r in caplog.records if "://" in r.getMessage()]

    caplog.clear()
    with STORES.add("redis", _Spy, replace=True), caplog.at_level(logging.INFO):
        environ = {"STORE_ENGINE": "redis", "STORE_PREFIX": "base"}
        async with Client(QuickMCP("t", environ=environ).server):
            pass
    assert lines() == [(logging.INFO, "store: redis, prefix base")]
    assert not [r for r in caplog.records if "://" in r.getMessage()]


async def test_the_boot_line_hides_the_redis_password(caplog):
    with caplog.at_level(logging.INFO):
        mcp = QuickMCP("t", environ={"REDIS_PASSWORD": "s3cret"})
        async with Client(mcp.server):
            pass
    assert "redis.password=***" in caplog.text
    assert "s3cret" not in caplog.text


async def test_the_redis_resource_closes_at_shutdown_and_the_store_is_built_again(
    monkeypatch,
):  # STO-19
    closed: list[int] = []
    real_aclose = Redis.aclose

    async def aclose(self):
        closed.append(1)
        await real_aclose(self)

    monkeypatch.setattr(Redis, "aclose", aclose)
    kept: list[object] = []  # held, so an id is never reused by a later object
    with STORES.add("redis", _UnpingedRedis, replace=True):
        mcp = QuickMCP("t", environ={"STORE_ENGINE": "redis"})

        @mcp.tool
        async def ids(store: Inject[Store], redis: Inject[Redis]) -> list[int]:
            kept.extend([store, redis])
            return [id(store), id(redis)]

        async with Client(mcp.server) as client:
            first = (await client.call_tool("ids", {})).data
        assert len(closed) == 1
        async with Client(mcp.server) as client:
            second = (await client.call_tool("ids", {})).data
        assert len(closed) == 2
    assert first[0] != second[0] and first[1] != second[1]


async def test_store_prefix_is_the_servers_base():  # STO-21
    assert QuickMCP("srv", environ={}).store_prefix == "srv"
    mcp = QuickMCP("srv", environ={"STORE_PREFIX": "base"})
    assert mcp.store_prefix == "base"
    with pytest.raises(AttributeError):
        mcp.store_prefix = "x"

    @mcp.tool
    async def written(store: Inject[Store]) -> bool:
        await store.put("k", 1)
        try:
            return await (await store._conn()).get("base:k") == b"1"
        finally:
            await store.delete("k")

    @mcp.tool
    async def channel(bus: Inject[Bus]) -> str:
        return bus._channel("t")

    async with Client(mcp.server) as client:
        assert (await client.call_tool("written", {})).data is True
        assert (await client.call_tool("channel", {})).data == "base:bus:t"


async def test_the_store_is_built_again_after_a_restart(store_environ, engine):
    name = f"t{uuid4().hex[:12]}"
    mcp = QuickMCP(name, environ=store_environ)
    stores: list[Store] = []

    @mcp.tool
    async def probe(store: Inject[Store]) -> dict:
        stores.append(store)
        return {"id": id(store), "value": await store.get("k")}

    @mcp.tool
    async def put(store: Inject[Store]) -> int:
        stores.append(store)
        await store.put("k", 1)
        return id(store)

    try:
        async with Client(mcp.server) as client:
            first = (await client.call_tool("put", {})).data
            again = (await client.call_tool("probe", {})).data
        async with Client(mcp.server) as client:
            second = (await client.call_tool("probe", {})).data
            third = (await client.call_tool("probe", {})).data
    finally:
        async with Store(engine, prefix=name) as cleanup:
            await cleanup.delete("k")
    assert first == again["id"] and second["id"] == third["id"]
    assert first != second["id"]
    assert stores[0] is not stores[2]
    assert second["value"] == 1


def test_importing_the_store_imports_no_engine():
    code = (
        "import sys, kubed.mcp.store\n"
        "bad = [m for m in ('redis', 'burner_redis', 'docket', 'fastmcp_tasks')"
        " if m in sys.modules]\n"
        "assert not bad, bad"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True
    )
    assert out.returncode == 0, out.stderr


async def test_a_tool_waits_for_a_change_another_tool_makes(store_environ, bounded):
    # A server's shape end to end: Inject[Store] and Inject[Bus] from one server's section.
    name = f"t{uuid4().hex[:12]}"
    mcp = QuickMCP(name, environ=store_environ)

    @mcp.tool
    async def start(store: Inject[Store]) -> dict:
        return await store.update(
            "task", lambda v: {"version": 1}, create=True, notify=True
        )

    @mcp.tool
    async def advance(store: Inject[Store]) -> dict:
        return await store.update(
            "task", lambda r: {"version": r["version"] + 1}, notify=True
        )

    @mcp.tool
    async def wait_for_two(store: Inject[Store], bus: Inject[Bus]) -> dict | None:
        async def check():
            record = await store.get("task")
            return record if record["version"] >= 2 else None

        return await bus.wait_for("changed:task", check, timeout=5)

    @mcp.tool
    async def channel(bus: Inject[Bus]) -> dict:
        return {"id": id(bus), "channel": bus._channel("t")}

    async with Client(mcp.server) as client:
        await client.call_tool("start", {})
        waiter = asyncio.create_task(client.call_tool("wait_for_two", {}))
        await asyncio.sleep(0.05)
        await client.call_tool("advance", {})
        assert (await bounded(waiter)).data == {"version": 2}
        first = (await client.call_tool("channel", {})).data
        second = (await client.call_tool("channel", {})).data
    assert first["id"] == second["id"]  # one Bus per server
    assert first["channel"] == f"{name}:bus:t"


async def test_one_inbox_per_server_on_the_store_prefix(store_environ):  # QUE-11
    name = f"t{uuid4().hex[:12]}"
    mcp = QuickMCP(name, environ=store_environ)

    @mcp.tool
    async def send(inbox: Inject[Inbox]) -> dict:
        return {"id": id(inbox), "sent": await inbox.send("a", {"n": 1})}

    @mcp.tool
    async def take(inbox: Inject[Inbox]) -> dict:
        got = await inbox.take("a", reader="r")
        return {"id": id(inbox), "got": [m for _, m in got], "key": inbox._key("a")}

    @mcp.tool
    async def clean(inbox: Inject[Inbox]) -> bool:
        return await inbox.delete("a")

    async with Client(mcp.server) as client:
        try:
            first = (await client.call_tool("send", {})).data
            second = (await client.call_tool("take", {})).data
        finally:
            await client.call_tool("clean", {})
    assert first["id"] == second["id"]  # one Inbox per server
    assert second["got"] == [{"n": 1}]
    assert second["key"] == f"{name}:inbox:a"


async def test_the_bus_and_the_store_share_one_engine():  # BUS-8
    def build(environ):
        mcp = QuickMCP("t", environ=environ)

        @mcp.tool
        async def engines(store: Inject[Store], bus: Inject[Bus]) -> list:
            return [bus._engine is store._engine, type(bus._engine).__name__]

        return mcp

    async with Client(build({}).server) as client:
        assert json.loads((await client.call_tool("engines", {})).content[0].text) == [
            True,
            "MemoryEngine",
        ]
    with STORES.add("spy", _Spy):
        async with Client(build({"STORE_ENGINE": "spy"}).server) as client:
            assert json.loads(
                (await client.call_tool("engines", {})).content[0].text
            ) == [True, "_Spy"]


async def test_the_buses_channels_follow_the_base_prefix(
    store_environ, bounded
):  # BUS-8, STO-21
    prefix = f"base{uuid4().hex[:8]}"
    mcp = QuickMCP("t", environ=store_environ | {"STORE_PREFIX": prefix})

    @mcp.tool
    async def heard(bus: Inject[Bus]) -> dict:
        pubsub = (await bus._engine.client()).pubsub()
        try:
            await pubsub.subscribe(f"{prefix}:bus:t")
            deadline = asyncio.get_running_loop().time() + 5
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                assert remaining > 0, "no subscribe confirmation"
                reply = await pubsub.get_message(
                    ignore_subscribe_messages=False, timeout=min(remaining, 1.0)
                )
                if reply is not None and reply.get("type") == "subscribe":
                    break
            n = await bus.publish("t", {"n": 1})
            message = None
            while message is None or message.get("type") != "message":
                remaining = deadline - asyncio.get_running_loop().time()
                assert remaining > 0, "no message"
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=min(remaining, 1.0)
                )
                if message is None:
                    message = {}
            channel = message["channel"]
            if isinstance(channel, bytes):
                channel = channel.decode()
            return {
                "heard": n,
                "channel": channel,
                "data": json.loads(message["data"]),
                "named": bus._channel("x"),
            }
        finally:
            await pubsub.aclose()

    async with Client(mcp.server) as client:
        assert (await bounded(client.call_tool("heard", {}))).data == {
            "heard": 1,
            "channel": f"{prefix}:bus:t",
            "data": {"n": 1},
            "named": f"{prefix}:bus:x",
        }


async def test_a_server_that_never_asks_for_a_bus_builds_none(monkeypatch):
    built: list[str] = []
    monkeypatch.setattr(Bus, "__aenter__", _recording(Bus.__aenter__, built))
    mcp = QuickMCP("t", environ={})

    @mcp.tool
    async def plain() -> int:
        return 1

    async with Client(mcp.server) as client:
        await client.call_tool("plain", {})
    assert built == []


async def test_a_redis_start_builds_the_store_not_the_bus(
    engine_name, store_environ, monkeypatch
):
    if engine_name == "memory":
        pytest.skip("memory builds nothing at start")
    built: list[str] = []
    monkeypatch.setattr(Bus, "__aenter__", _recording(Bus.__aenter__, built))
    monkeypatch.setattr(Store, "__aenter__", _recording(Store.__aenter__, built))
    mcp = QuickMCP(f"t{uuid4().hex[:12]}", environ=store_environ)
    async with Client(mcp.server):
        assert built == ["Store"]


async def test_the_bus_closes_at_shutdown_and_is_built_again(store_environ):
    mcp = QuickMCP(f"t{uuid4().hex[:12]}", environ=store_environ)

    seen: list[Bus] = []

    @mcp.tool
    async def which(bus: Inject[Bus]) -> int:
        seen.append(bus)
        return 1

    for _ in range(2):
        async with Client(mcp.server) as client:
            await client.call_tool("which", {})
    first, second = seen
    assert first is not second
    assert first._closed


def _recording(original, built):
    async def enter(self):
        built.append(type(self).__name__)
        return await original(self)

    return enter


async def test_a_listener_and_a_wait_for_end_when_their_server_stops(store_environ):
    mcp = QuickMCP(f"t{uuid4().hex[:12]}", environ=store_environ)
    tasks: list[asyncio.Task] = []
    checks: list[int] = []
    subscribed = asyncio.Event()
    entered: list[int] = []

    async def follow(bus: Bus) -> None:
        async with bus.listen("t") as messages:
            entered.append(1)
            if len(entered) == 2:
                subscribed.set()
            async for _ in messages:
                pass

    async def wait(bus: Bus) -> None:
        def check():
            checks.append(1)
            if len(checks) == 1:
                entered.append(1)
                if len(entered) == 2:
                    subscribed.set()

        assert await bus.wait_for("t", check, timeout=60) is None

    @mcp.tool
    async def spawn(bus: Inject[Bus]) -> int:
        tasks.extend([asyncio.create_task(follow(bus)), asyncio.create_task(wait(bus))])
        await asyncio.wait_for(subscribed.wait(), 5)
        return 1

    async with Client(mcp.server) as client:
        await client.call_tool("spawn", {})
    done, pending = await asyncio.wait(tasks, timeout=5)
    for task in pending:
        task.cancel()
    assert not pending
    assert all(task.exception() is None for task in done)
    assert len(checks) <= 2


class _Client:
    async def ping(self) -> None:
        import redis.exceptions

        _Pinged.pings += 1
        if _Pinged.down:
            raise redis.exceptions.ConnectionError(f"auth failed at {SECRET}")
        if _Pinged.hang:
            await anyio.sleep(10)


class _Pinged(MemoryEngine):
    """A remote engine whose ping is counted, and can fail or hang."""

    remote = True
    pings = 0
    down = False
    hang = False

    async def client(self):
        return _Client()

    @classmethod
    def reset(cls) -> None:
        cls.pings, cls.down, cls.hang = 0, False, False


def test_a_remote_store_is_ready_by_a_ping(caplog):  # HLT-10, Review Focus 1
    _Pinged.reset()
    try:
        with STORES.add("pinged", _Pinged):
            mcp = QuickMCP(
                "t",
                environ={"STORE_ENGINE": "pinged"},
                components=[HealthComponent(ready_ttl=0)],
            )
            with (
                caplog.at_level(logging.ERROR, logger="kubed.mcp.health"),
                TestClient(mcp.server.http_app()) as client,
            ):
                assert _Pinged.pings == 1
                ready = client.get("/ready")
                assert ready.status_code == 200
                assert ready.json()["components"]["store"] == {
                    "status": "ok",
                    "detail": None,
                }
                assert _Pinged.pings == 2
                health = client.get("/health")
                assert health.json()["components"]["store"] == {
                    "engine": "pinged",
                    "prefix": "t",
                }
                _Pinged.down = True
                down = client.get("/ready")
                assert down.status_code == 503
                assert down.json()["status"] == "failed"
                assert down.json()["components"]["store"] == {
                    "status": "failed",
                    "detail": "raised StoreUnavailable",
                }
                after = client.get("/health")
                assert after.status_code == 200
                for answer in (ready, health, down, after):
                    assert SECRET not in answer.text
        assert SECRET not in caplog.text
        assert "_StoreComponent ready() raised StoreUnavailable" in caplog.text
    finally:
        _Pinged.reset()


def test_a_hung_store_ping_times_out():  # Review Focus 2
    _Pinged.reset()
    try:
        with STORES.add("pinged", _Pinged):
            mcp = QuickMCP(
                "t",
                environ={"STORE_ENGINE": "pinged"},
                components=[HealthComponent(ready_timeout=0.2, ready_ttl=0)],
            )
            with TestClient(mcp.server.http_app()) as client:
                _Pinged.hang = True
                began = time.monotonic()
                answer = client.get("/ready")
                assert time.monotonic() - began < 2
        assert answer.status_code == 503
        assert answer.json()["components"]["store"] == {
            "status": "failed",
            "detail": "timed out after 0.2s",
        }
    finally:
        _Pinged.reset()


def test_a_memory_store_reports_no_readiness():
    assert anyio.run(_StoreComponent().ready, StoreSettings()) is None
    with TestClient(QuickMCP("t", environ={}).server.http_app()) as client:
        answer = client.get("/ready")
    assert (answer.status_code, answer.json()) == (
        200,
        {"status": "ok", "components": {}},
    )


def test_a_redis_store_is_ready_by_a_ping(engine_name, store_environ):  # HLT-10
    mcp = QuickMCP(
        f"t{uuid4().hex[:12]}",
        environ=store_environ,
        components=[HealthComponent(ready_ttl=0)],
    )
    with TestClient(mcp.server.http_app()) as client:
        answer = client.get("/ready")
    assert answer.status_code == 200
    got = answer.json()["components"]
    if engine_name == "memory":
        assert "store" not in got
    else:
        assert got["store"] == {"status": "ok", "detail": None}
