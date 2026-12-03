"""The ``store`` built-in: its section, its singleton and its start."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from uuid import uuid4

import pytest
from fastmcp import Client

from kubed.mcp import Inject, QuickMCP, config_schema
from kubed.mcp.bus import Bus
from kubed.mcp.store import Store, StoreUnavailable, _masked

pytestmark = pytest.mark.unit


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


def test_every_server_has_a_store_section_at_its_defaults():
    mcp = QuickMCP("t", environ={})
    assert mcp.config.store.url.get_secret_value() == "memory://"
    assert mcp.config.store.prefix is None
    assert "store" in config_schema()["properties"]


def test_an_unknown_scheme_is_a_load_error():
    with pytest.raises(ValueError) as raised:
        QuickMCP("t", environ={"STORE_URL": "http://example.com"})
    text = str(raised.value)
    assert "store.url (env STORE_URL)" in text
    assert "unknown scheme 'http'; use memory://, redis:// or rediss://" in text
    assert "example.com" not in text


def test_a_servers_own_store_url_says_to_hook_the_built_in():
    from kubed.mcp import Config, Field, config

    @config()
    class Root(Config):
        url: str = Field("x", doc="Mine.", env="STORE_URL")

    with pytest.raises(ValueError) as raised:
        QuickMCP("t", sections=[Root], environ={})
    assert str(raised.value) == (
        "The env var 'STORE_URL' is declared by both url and store.url"
        "; to keep your own, hook the built-in: hooks={'store': ...}"
    )


@pytest.mark.parametrize("prefix", [None, "p"])
async def test_a_tool_gets_the_servers_store(store_url, prefix):
    name = f"t{uuid4().hex[:12]}"
    settings = {"url": store_url} | ({"prefix": prefix} if prefix else {})
    mcp = QuickMCP(name, config={"store": settings})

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
    import kubed.mcp.store as module

    real_engine, real_enter, real_init = (
        module.MemoryEngine.open,
        Store.__aenter__,
        Store.__init__,
    )

    async def engine(cls, url):
        calls.append("engine")
        return await real_engine(url)

    async def enter(self):
        calls.append("enter")
        return await real_enter(self)

    def init(self, *args, **kwargs):
        calls.append("init")
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(module.MemoryEngine, "open", classmethod(engine))
    monkeypatch.setattr(Store, "__aenter__", enter)
    monkeypatch.setattr(Store, "__init__", init)
    mcp = QuickMCP("t", environ={})
    async with Client(mcp.server):
        pass
    assert calls == []


async def test_a_redis_store_is_pinged_at_start(store_url, monkeypatch):
    if not store_url.startswith("redis"):
        pytest.skip("memory:// is not pinged")
    entered: list[str] = []
    real_enter = Store.__aenter__

    async def enter(self):
        entered.append("enter")
        return await real_enter(self)

    monkeypatch.setattr(Store, "__aenter__", enter)
    mcp = QuickMCP(f"t{uuid4().hex[:12]}", config={"store": {"url": store_url}})
    async with Client(mcp.server):
        assert entered == ["enter"]


async def test_a_refused_redis_fails_the_boot_without_its_password(caplog):
    mcp = QuickMCP(
        "t",
        config={"store": {"url": "redis://u:s3cret@127.0.0.1:1/0?password=s3cret"}},
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(BaseException) as caught:
        async with Client(mcp.server):
            pass
    error = _found(caught.value, StoreUnavailable)
    assert str(error) == (
        "the store at redis://***@127.0.0.1:1/0?password=*** can't be reached: "
        "ConnectionError"
    )
    assert "s3cret" not in caplog.text and "s3cret" not in str(error)


async def test_a_lost_connection_is_store_unavailable(store, monkeypatch):
    if not store._url.startswith("redis"):
        pytest.skip("memory:// has no connection to lose")
    from redis.exceptions import ConnectionError

    async def lost(*args, **kwargs):
        raise ConnectionError("pw")

    monkeypatch.setattr(store._client, "get", lost)
    with pytest.raises(StoreUnavailable) as raised:
        await store.get("k")
    assert "pw" not in str(raised.value)


async def test_the_start_line_names_the_store(caplog):
    for environ, line in (
        ({}, "store: memory://, prefix t"),
        ({"STORE_PREFIX": "p"}, "store: memory://, prefix p"),
    ):
        caplog.clear()
        with caplog.at_level(logging.INFO):
            async with Client(QuickMCP("t", environ=environ).server):
                pass
        lines = [r for r in caplog.records if r.name == "kubed.mcp.store"]
        assert [(r.levelno, r.getMessage()) for r in lines] == [(logging.INFO, line)]


async def test_the_boot_line_hides_a_set_store_url(caplog):
    with caplog.at_level(logging.INFO):
        mcp = QuickMCP("t", environ={"STORE_URL": "memory://x"})
        async with Client(mcp.server):
            pass
    assert "store.url=***" in caplog.text
    assert "memory://x" not in caplog.text.replace("store: memory://x", "")


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("memory://other", "memory://other"),
        ("redis://cache.example.com:6379/0", "redis://cache.example.com:6379/0"),
        ("redis://:pw@cache.example.com/1", "redis://***@cache.example.com/1"),
        ("rediss://u:pw@cache.example.com", "rediss://***@cache.example.com"),
        ("redis://token@cache.example.com", "redis://***@cache.example.com"),
        ("redis://u:pa/ss@cache.example.com/0", "redis://***@cache.example.com/0"),
        ("redis://u:p?w#x@cache.example.com", "redis://***@cache.example.com"),
        (
            "redis://cache.example.com/0?password=pw&db=2",
            "redis://cache.example.com/0?password=***&db=2",
        ),
    ],
)
def test_masked_hides_credentials(url, shown):
    assert _masked(url) == shown


async def test_the_store_closes_at_shutdown_and_is_built_again(store_url):
    name = f"t{uuid4().hex[:12]}"
    mcp = QuickMCP(name, config={"store": {"url": store_url}})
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
        assert stores[0]._client is None
        async with Client(mcp.server) as client:
            second = (await client.call_tool("probe", {})).data
            third = (await client.call_tool("probe", {})).data
    finally:
        async with Store(store_url, prefix=name) as cleanup:
            await cleanup.delete("k")
    assert first == again["id"] and second["id"] == third["id"]
    assert first != second["id"]
    assert stores[0] is not stores[2]
    assert second["value"] == 1
    assert stores[2]._client is None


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


async def test_a_tool_waits_for_a_change_another_tool_makes(store_url, bounded):
    # Hotline's shape end to end: Inject[Store] and Inject[Bus] from one server's section.
    name = f"t{uuid4().hex[:12]}"
    mcp = QuickMCP(name, config={"store": {"url": store_url}})

    @mcp.tool
    async def start(store: Inject[Store]) -> dict:
        return await store.update("task", lambda v: {"version": 1}, create=True, notify=True)

    @mcp.tool
    async def advance(store: Inject[Store]) -> dict:
        return await store.update("task", lambda r: {"version": r["version"] + 1}, notify=True)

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


async def test_the_buses_channels_follow_the_sections_prefix(store_url):
    mcp = QuickMCP("t", config={"store": {"url": store_url, "prefix": "shared"}})

    @mcp.tool
    async def channel(bus: Inject[Bus]) -> str:
        return bus._channel("x")

    async with Client(mcp.server) as client:
        assert (await client.call_tool("channel", {})).data == "shared:bus:x"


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


async def test_a_redis_start_builds_the_store_not_the_bus(store_url, monkeypatch):
    if store_url == "memory://":
        pytest.skip("memory:// builds nothing at start")
    built: list[str] = []
    monkeypatch.setattr(Bus, "__aenter__", _recording(Bus.__aenter__, built))
    monkeypatch.setattr(Store, "__aenter__", _recording(Store.__aenter__, built))
    mcp = QuickMCP(f"t{uuid4().hex[:12]}", config={"store": {"url": store_url}})
    async with Client(mcp.server):
        assert built == ["Store"]


async def test_the_bus_closes_at_shutdown_and_is_built_again(store_url):
    mcp = QuickMCP(f"t{uuid4().hex[:12]}", config={"store": {"url": store_url}})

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
    assert first._store._client is None


def _recording(original, built):
    async def enter(self):
        built.append(type(self).__name__)
        return await original(self)

    return enter


async def test_a_listener_and_a_wait_for_end_when_their_server_stops(store_url):
    mcp = QuickMCP(f"t{uuid4().hex[:12]}", config={"store": {"url": store_url}})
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
