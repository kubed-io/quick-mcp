"""The store's engines, values and keys."""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from typing import ClassVar
from uuid import uuid4

import pytest

from kubed.mcp import Inject
from kubed.mcp.redis import Redis, RedisSettings
from kubed.mcp.store import (
    STORES,
    Engine,
    MemoryEngine,
    RedisEngine,
    Store,
    StoreUnavailable,
    _engines,
    _ex,
    _guarded,
)

pytestmark = pytest.mark.unit

HOST = "127.0.0.1"


async def test_a_value_reads_back_as_written(store):
    for value in ({"a": [1, 2.5, "é", True, None]}, [1], "s", 3, 2.5, False, {}):
        await store.put("k", value)
        assert await store.get("k") == value


async def test_a_missing_key_reads_none(store):
    assert await store.get("nope") is None


async def test_get_many_keeps_the_order(store):
    await store.put("a", 1)
    await store.put("b", 2)
    assert await store.get_many(["b", "missing", "a"]) == [2, None, 1]
    assert await store.get_many([]) == []


async def test_delete_says_whether_there_was_one(store):
    await store.put("k", 1)
    assert await store.delete("k") is True
    assert await store.delete("k") is False


@pytest.mark.parametrize(
    "value", [(1, 2), {1: "a"}, float("nan"), {"a": object()}, None, b"x", {1}]
)
async def test_put_refuses_what_json_does_not_read_back_equal(store, value):
    with pytest.raises(TypeError, match="'k'"):
        await store.put("k", value)
    assert await store.get("k") is None


@pytest.mark.parametrize(
    "ttl",
    [0, -1, float("inf"), float("nan"), True, "5", 1e308, 2**80, 10**400, -(10**400)],
)
async def test_a_ttl_that_is_not_seconds_above_zero_is_refused(store, ttl):
    message = "ttl must be a number of seconds > 0, or None"
    with pytest.raises(ValueError, match=message):
        await store.put("k", 1, ttl=ttl)
    assert await store.get("k") is None
    await store.put("k", 1)
    with pytest.raises(ValueError, match=message):
        await store.update("k", lambda v: v, ttl=ttl)
    with pytest.raises(ValueError, match=message):
        await store.touch("k", ttl)
    assert await store.get("k") == 1
    assert await (await store._conn()).ttl(store._full("k")) == -1


def test_ex_rounds_up_and_none_is_no_expiry():
    assert _ex(2.5) == 3
    assert _ex(0.2) == 1
    assert _ex(7) == 7
    assert _ex(None) is None


async def test_a_ttl_is_written_in_whole_seconds_of_at_least_one(store):
    await store.put("k", 1, ttl=0.2)
    assert 0 <= await (await store._conn()).ttl(store._full("k")) <= 1
    await store.put("k", 1, ttl=2.5)
    assert 2 <= await (await store._conn()).ttl(store._full("k")) <= 3
    await store.put("k", 1)
    assert await (await store._conn()).ttl(store._full("k")) == -1


@pytest.mark.parametrize("key", ["", " a", "a b", "a\tb", "a\nb", "a\x00b", "a\x7fb"])
async def test_a_key_with_whitespace_or_a_control_character_is_refused(store, key):
    with pytest.raises(ValueError, match="empty or holds whitespace or a control"):
        await store.get(key)
    with pytest.raises(ValueError):
        await store.put(key, 1)
    with pytest.raises(ValueError):
        await store.delete(key)
    with pytest.raises(ValueError):
        await store.get_many([key])


async def test_a_key_that_is_not_a_string_is_a_type_error(store):
    for call in (
        store.get(3),
        store.put(3, 1),
        store.delete(3),
        store.get_many([3]),
    ):
        with pytest.raises(TypeError):
            await call


async def test_every_key_is_written_under_the_prefix(engine):
    first, second = f"pfx{uuid4().hex[:12]}", f"pfx{uuid4().hex[:12]}"
    async with (
        Store(engine, prefix=first) as one,
        Store(engine, prefix=second) as two,
    ):
        try:
            await one.put("k", 1)
            assert await two.get("k") is None
            assert await (await one._conn()).get(f"{first}:k") == b"1"
        finally:
            await one.delete("k")


async def test_two_stores_on_one_loop_share_records_by_prefix():
    async with Store(MemoryEngine(), prefix="p") as one:
        async with (
            Store(MemoryEngine(), prefix="p") as two,
            Store(MemoryEngine(), prefix="q") as other,
        ):
            await one.put("k", 1)
            assert await two.get("k") == 1
            assert await other.get("k") is None
        await one.put("k", 2)
        assert await one.get("k") == 2
    async with Store(MemoryEngine(), prefix="p") as again:
        assert await again.get("k") == 2
        await again.delete("k")


async def test_a_store_built_on_one_loop_is_used_on_another():  # Review Focus 3
    store = Store(MemoryEngine(), prefix="p")

    async def work(store: Store) -> object:
        await store.put("k", 1)
        try:
            return await store.get("k")
        finally:
            await store.delete("k")

    assert await asyncio.to_thread(asyncio.run, work(store)) == 1

    class Spy(MemoryEngine):
        def __init__(self) -> None:
            self.loops: list[int] = []

        async def client(self):
            self.loops.append(id(asyncio.get_running_loop()))
            return await super().client()

    spy = Spy()
    spied = Store(spy, prefix="p")

    async def one_get(store: Store) -> object:
        return await store.get("k")

    assert await spied.get("k") is None
    assert await asyncio.to_thread(asyncio.run, one_get(spied)) is None
    assert len(spy.loops) == 2 and spy.loops[0] != spy.loops[1]
    assert spy.loops[0] == id(asyncio.get_running_loop())
    assert (await spy.client()) is _engines[id(asyncio.get_running_loop())][1]


async def test_a_value_that_does_not_parse_reads_as_missing(store, caplog):
    await (await store._conn()).set(store._full("k"), b"{nope")
    assert await store.get("k") is None and await store.get_many(["k"]) == [None]
    (record,) = [r for r in caplog.records if r.name == "kubed.mcp.store"]
    assert (record.levelno, record.getMessage()) == (
        logging.ERROR,
        "the store's value at 'k' is not JSON and reads as missing",
    )


def _hide_the_engine_modules(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "burner_redis", None)
    monkeypatch.setitem(sys.modules, "redis", None)
    monkeypatch.setitem(sys.modules, "redis.asyncio", None)


ENGINE_FACTORIES = [
    pytest.param(MemoryEngine, id="memory"),
    pytest.param(lambda: RedisEngine(Redis(RedisSettings())), id="redis"),
]


@pytest.mark.parametrize("factory", ENGINE_FACTORIES)
def test_without_the_extra_building_a_store_names_it(monkeypatch, factory):  # STO-12
    _hide_the_engine_modules(monkeypatch)
    with pytest.raises(ImportError, match=r"^the store needs kubed-mcp\[store\]$"):
        Store(factory(), prefix="p")


def test_a_url_is_no_engine():  # Review Focus 1
    from kubed.mcp.bus import Bus

    with pytest.raises(TypeError, match=r"^Store takes an Engine, got str$"):
        Store("memory://", prefix="p")
    with pytest.raises(TypeError, match=r"^Bus takes an Engine, got str$"):
        Bus("memory://", prefix="p")


class _Remote(Engine):
    """A remote engine that is never asked for a client: for the guard alone."""

    remote = True

    @property
    def where(self) -> str:
        return "h:1"


class _Local(_Remote):
    remote = False


async def test_a_store_unreachable_message_names_the_engine_not_a_credential():
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import MaxConnectionsError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    cases = [
        (RedisConnectionError("s3cret"), "can't be reached: ConnectionError"),
        (RedisTimeoutError("s3cret"), "can't be reached: TimeoutError"),
        (MaxConnectionsError("s3cret"), "has no free connection: the pool is full"),
    ]
    for noun in ("store", "bus"):
        for error, tail in cases:
            with pytest.raises(StoreUnavailable) as raised:
                async with _guarded(_Remote(), noun):
                    raise error
            assert str(raised.value) == f"the {noun} at h:1 {tail}"
            assert raised.value.__cause__ is None
            assert raised.value.__suppress_context__ is True
            assert "s3cret" not in str(raised.value)
    for error, _ in cases:
        with pytest.raises(type(error)) as raised:
            async with _guarded(_Local(), "store"):
                raise error
        assert raised.value is error


async def test_a_refused_redis_is_unavailable_without_its_password():
    redis = Redis(RedisSettings(host=HOST, port=1, username="u", password="secret"))
    store = Store(RedisEngine(redis), prefix="p")
    try:
        with pytest.raises(StoreUnavailable) as raised:
            await store.__aenter__()
        text = str(raised.value)
        assert text == f"the store at {HOST}:1 can't be reached: ConnectionError"
        assert "secret" not in text
        assert raised.value.__cause__ is None
        assert raised.value.__suppress_context__ is True
    finally:
        await redis.aclose()


async def test_update_writes_what_fn_returns(store):
    await store.put("k", {"n": 1})
    assert await store.update("k", lambda v: {"n": v["n"] + 1}) == {"n": 2}
    assert await store.get("k") == {"n": 2}


async def test_fn_may_be_a_coroutine_function(store):
    await store.put("k", 1)

    async def fn(v):
        await asyncio.sleep(0)
        return v + 1

    assert await store.update("k", fn) == 2
    assert await store.get("k") == 2


async def test_a_missing_key_is_not_passed_to_fn_without_create(store):
    calls = []
    assert await store.update("k", lambda v: calls.append(v) or 1) is None
    assert calls == []
    assert await store.get("k") is None


async def test_create_passes_none_and_writes(store):
    seen = []

    def fn(v):
        seen.append(v)
        return {"by": "a"}

    assert await store.update("k", fn, create=True) == {"by": "a"}
    assert seen == [None]
    assert await store.get("k") == {"by": "a"}


async def test_delete_removes_the_key_and_returns_none(store):
    await store.put("k", 1)
    assert await store.update("k", lambda v: Store.DELETE) is None
    assert await store.get("k") is None
    assert await store.delete("k") is False


async def test_keep_writes_nothing_and_returns_the_value(store):
    await store.put("k", [1], ttl=100)
    assert await store.update("k", lambda v: Store.KEEP, ttl=5) == [1]
    assert await (await store._conn()).ttl(store._full("k")) > 50


def test_the_sentinels_are_distinct_and_named():
    assert Store.DELETE is not Store.KEEP
    assert repr(Store.DELETE) == "Store.DELETE"
    assert repr(Store.KEEP) == "Store.KEEP"


async def test_fn_returning_none_is_a_type_error(store):
    await store.put("k", 1)
    with pytest.raises(TypeError, match=r"'k'.*Store\.DELETE.*Store\.KEEP"):
        await store.update("k", lambda v: None)
    assert await store.get("k") == 1


async def test_fn_returning_what_json_refuses_writes_nothing(store):
    await store.put("k", 1)
    with pytest.raises(TypeError, match="'k'"):
        await store.update("k", lambda v: (1, 2))
    assert await store.get("k") == 1


async def test_a_write_between_the_read_and_the_write_calls_fn_again(store):
    await store.put("k", {"n": 1})
    seen = []

    async def fn(v):
        seen.append(v)
        if len(seen) == 1:
            await store.put("k", {"n": 10})
        return {"n": v["n"] + 1}

    assert await store.update("k", fn) == {"n": 11}
    assert seen == [{"n": 1}, {"n": 10}]


async def test_ten_lost_races_raise_store_conflict(store):
    await store.put("k", 0)
    calls = []

    async def fn(v):
        calls.append(v)
        await store.put("k", len(calls) * 100)
        return v + 1

    with pytest.raises(
        RuntimeError, match="the store's update of 'k' lost to another writer 10 times"
    ):
        await store.update("k", fn)
    assert len(calls) == 10


async def test_a_key_deleted_between_tries_ends_with_none_without_create(store):
    await store.put("k", 1)
    calls = []

    async def fn(v):
        calls.append(v)
        await store.put("k", 2)
        await store.delete("k")
        return v + 1

    assert await store.update("k", fn) is None
    assert calls == [1]


async def test_two_creates_leave_one_holder(store):
    claimers = 20
    reads = []
    everyone_read = asyncio.Event()

    async def claim(who):
        async def fn(v):
            reads.append(v)
            if len(reads) >= claimers:
                everyone_read.set()
            await asyncio.wait_for(everyone_read.wait(), 5)
            return Store.KEEP if v else {"holder": who}

        return await store.update("name", fn, create=True)

    results = await asyncio.gather(*(claim(f"c{i}") for i in range(claimers)))
    assert reads.count(None) == claimers
    assert len({r["holder"] for r in results}) == 1
    assert await store.get("name") == results[0]


async def test_update_compares_the_bytes_it_read(store):
    await (await store._conn()).set(store._full("k"), b'{"b": 1,  "a": 2}')
    calls = []
    assert await store.update("k", lambda v: calls.append(v) or {**v, "c": 3}) == {
        "a": 2,
        "b": 1,
        "c": 3,
    }
    assert len(calls) == 1


async def test_a_value_that_does_not_parse_is_replaced_only_with_create(store):
    full = store._full("k")
    await (await store._conn()).set(full, b"{nope")
    calls = []

    def fn(v):
        calls.append(v)
        return {"ok": 1}

    assert await store.update("k", fn) is None
    assert calls == []
    assert await (await store._conn()).get(full) == b"{nope"
    assert await store.update("k", fn, create=True) == {"ok": 1}
    assert calls == [None]
    assert await store.get("k") == {"ok": 1}


async def test_update_sets_the_expiry_from_ttl(store):
    await store.put("k", 1)
    await store.update("k", lambda v: v + 1, ttl=100)
    assert 0 < await (await store._conn()).ttl(store._full("k")) <= 100
    await store.update("k", lambda v: v + 1)
    assert await (await store._conn()).ttl(store._full("k")) == -1


async def _listed(store, prefix=""):
    return [key async for key in store.keys(prefix)]


async def _ttl(store, key):
    return await (await store._conn()).ttl(store._full(key))


async def test_put_sets_the_expiry_and_a_write_without_ttl_keeps_it_forever(store):
    await store.put("k", 1, ttl=100)
    assert 0 < await _ttl(store, "k") <= 100
    await store.put("k", 1)
    assert await _ttl(store, "k") == -1


async def test_a_value_expires(store):
    await store.put("k", 1, ttl=1)
    await asyncio.sleep(1.5)
    assert await store.get("k") is None


async def test_touch_resets_the_expiry_and_keeps_the_value(store):
    await store.put("k", {"a": [1, 2]}, ttl=100)
    assert await store.touch("k", 5) is True
    assert 0 <= await _ttl(store, "k") <= 5
    assert await store.get("k") == {"a": [1, 2]}


async def test_touch_none_makes_it_never_expire(store):
    await store.put("k", {"a": [1, 2]}, ttl=100)
    assert await store.touch("k", None) is True
    assert await _ttl(store, "k") == -1
    assert await store.get("k") == {"a": [1, 2]}


async def test_touch_on_a_missing_key_does_nothing(store):
    assert await store.touch("k", 5) is False
    assert await store.touch("k", None) is False
    assert await store.get("k") is None


async def test_keys_lists_the_keys_under_a_prefix(store):
    for key in ("a:1", "a:2", "b:1"):
        await store.put(key, 1)
    assert sorted(await _listed(store, "a:")) == ["a:1", "a:2"]
    assert sorted(await _listed(store)) == ["a:1", "a:2", "b:1"]


async def test_keys_take_their_prefix_literally(engine):
    tag = uuid4().hex[:10]
    async with (
        Store(engine, prefix=f"kb?{tag}") as odd,
        Store(engine, prefix=f"kbx{tag}") as plain,
    ):
        try:
            for key in ("a*b", "axb", "a[1]", "a\\b"):
                await odd.put(key, 1)
            await plain.put("a*z", 1)
            assert (await _listed(odd, "a*")) == ["a*b"]
            assert (await _listed(odd, "a[")) == ["a[1]"]
            assert (await _listed(odd, "a\\")) == ["a\\b"]
            assert sorted(await _listed(odd)) == ["a*b", "a[1]", "a\\b", "axb"]
            assert (await _listed(plain)) == ["a*z"]
        finally:
            for key in ("a*b", "axb", "a[1]", "a\\b"):
                await odd.delete(key)
            await plain.delete("a*z")


async def test_keys_yields_each_once(store):
    for i in range(300):
        await store.put(f"k{i}", i)
    listed = await _listed(store)
    assert len(listed) == len(set(listed)) == 300


async def test_keys_refuses_a_prefix_that_is_not_a_string(store):
    with pytest.raises(TypeError):
        await _listed(store, 1)


# --- the engines are the group stores.mcp.kubed.io (ENT-11, ENT-13) ---


def test_the_builtin_engines_are_memory_and_redis():  # ENT-13
    assert STORES.names == ("memory", "redis")
    assert STORES.scheme_attr is None
    assert STORES.get("memory") is MemoryEngine
    assert STORES.get("redis") is RedisEngine
    assert issubclass(MemoryEngine, Engine) and issubclass(RedisEngine, Engine)
    assert not MemoryEngine.remote and RedisEngine.remote


def test_the_builtin_entries_are_in_the_distributions_metadata():  # ENT-11
    from importlib import metadata

    points = metadata.entry_points(group="stores.mcp.kubed.io")
    assert {p.name for p in points} == {"memory", "redis"}
    assert {p.dist.name for p in points} == {"kubed-mcp"}


def test_an_unknown_engine_lists_the_installed_names():  # STO-16, ENT-11
    from kubed.mcp import StoreSettings

    with pytest.raises(ValueError, match=r"unknown engine 'amqp'; use memory or redis"):
        StoreSettings(engine="amqp")


async def test_a_distribution_adds_an_engine(tmp_path, monkeypatch):  # ENT-11
    from entrypoint_dists import dist, installed

    from kubed.mcp import StoreSettings
    from kubed.mcp import store as module
    from kubed.mcp.entrypoints import Group

    prefix = dist(
        tmp_path,
        "kubed-memcache",
        "stores.mcp.kubed.io",
        {"memcache": "@eng:CacheEngine"},
        eng="""
        from kubed.mcp.store import MemoryEngine

        class CacheEngine(MemoryEngine):
            pass
        """,
    )
    installed(monkeypatch, tmp_path)
    group = Group("stores.mcp.kubed.io", base=module.Engine, required=True)
    monkeypatch.setattr(module, "STORES", group)
    try:
        assert "memcache" in group.names
        # the name validates with the engine's module never imported
        assert StoreSettings(engine="memcache").engine == "memcache"
        assert f"{prefix}eng" not in sys.modules
        async with Store(group.get("memcache")(), prefix="p") as store:
            await store.put("k", 1)
            assert await store.get("k") == 1
            await store.delete("k")
        with pytest.raises(ValueError, match=r"unknown engine 'amqp'; use .*memcache"):
            StoreSettings(engine="amqp")
    finally:
        for name in [n for n in sys.modules if n.startswith(prefix)]:
            del sys.modules[name]


def test_a_missing_dependency_names_a_third_party_engine(tmp_path, monkeypatch):
    from entrypoint_dists import dist, installed

    from kubed.mcp import store as module
    from kubed.mcp.entrypoints import Group

    prefix = dist(
        tmp_path,
        "kubed-needy",
        "stores.mcp.kubed.io",
        {"needy": "@eng:NeedyEngine"},
        eng="""
        from kubed.mcp.store import MemoryEngine

        class NeedyEngine(MemoryEngine):
            @classmethod
            def check(cls):
                import not_installed_anywhere  # noqa: F401
        """,
    )
    installed(monkeypatch, tmp_path)
    monkeypatch.setattr(
        module,
        "STORES",
        Group("stores.mcp.kubed.io", base=module.Engine, required=True),
    )
    try:
        with pytest.raises(ImportError) as raised:
            Store(module.STORES.get("needy")(), prefix="p")
        text = str(raised.value)
        assert "NeedyEngine" in text and "kubed-needy" in text
        assert "not_installed_anywhere" in text and "kubed-mcp[store]" not in text
    finally:
        for name in [n for n in sys.modules if n.startswith(prefix)]:
            del sys.modules[name]


def test_the_store_group_is_required(monkeypatch):  # ENT-2, ENT-11
    from importlib import metadata

    from kubed.mcp import StoreSettings
    from kubed.mcp import store as module
    from kubed.mcp.entrypoints import Group

    monkeypatch.setattr(metadata, "entry_points", lambda **_: [])
    monkeypatch.setattr(
        module,
        "STORES",
        Group(
            "stores.mcp.kubed.io",
            base=module.Engine,
            required=True,
            distribution="kubed-mcp",
        ),
    )
    with pytest.raises(RuntimeError, match="install kubed-mcp "):
        _ = module.STORES.names
    with pytest.raises(ValueError, match="install kubed-mcp "):
        StoreSettings(engine="memory")


def test_a_server_that_never_opens_a_store_imports_no_engine():  # ENT-3
    import subprocess

    code = (
        "import sys\n"
        "from kubed.mcp.store import StoreSettings, STORES\n"
        "StoreSettings(engine='redis'); STORES.names\n"
        "bad = [m for m in ('redis', 'burner_redis') if m in sys.modules]\n"
        "assert not bad, bad"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True
    )
    assert out.returncode == 0, out.stderr


# --- a broken sibling, and an engine the container builds (ENT-1, ENT-4, ENT-5) ---


def _engines_dist(tmp_path, monkeypatch, engine_src):
    from entrypoint_dists import dist, installed

    from kubed.mcp import store as module
    from kubed.mcp.entrypoints import Group

    prefix = dist(
        tmp_path,
        "kubed-memcache",
        "stores.mcp.kubed.io",
        {"memcache": "@eng:CacheEngine"},
        eng=engine_src,
    )
    dist(
        tmp_path,
        "kubed-bad",
        "stores.mcp.kubed.io",
        {"broken": "@b:Broken"},
        b="raise RuntimeError('boom')\n",
    )
    installed(monkeypatch, tmp_path)
    group = Group("stores.mcp.kubed.io", base=module.Engine, required=True)
    monkeypatch.setattr(module, "STORES", group)
    return prefix


async def test_an_engine_works_beside_a_broken_sibling(tmp_path, monkeypatch):  # STO-16
    from kubed.mcp import StoreSettings

    prefix = _engines_dist(
        tmp_path,
        monkeypatch,
        """
        from kubed.mcp.store import MemoryEngine

        class CacheEngine(MemoryEngine):
            pass
        """,
    )
    from kubed.mcp import store as module

    try:
        assert StoreSettings(engine="memcache").engine == "memcache"
        async with Store(module.STORES.get("memcache")(), prefix="p") as store:
            await store.put("k", 1)
            assert await store.get("k") == 1
            await store.delete("k")
        with pytest.raises(ValueError, match=r"unknown engine 'amqp'; use .*memcache"):
            StoreSettings(engine="amqp")
    finally:
        for name in [n for n in sys.modules if n.startswith(prefix)]:
            del sys.modules[name]


async def test_an_engine_is_built_by_the_container(tmp_path, monkeypatch):  # ENT-1
    from fastmcp import Client

    from kubed.mcp import QuickMCP

    class Tag:
        seen: ClassVar[list] = []

    prefix = _engines_dist(
        tmp_path,
        monkeypatch,
        """
        from kubed.mcp.store import MemoryEngine

        class CacheEngine(MemoryEngine):
            def __init__(self, tag: 'Tag'):
                tag.seen.append(self)
        """,
    )
    try:
        import importlib

        importlib.import_module(f"{prefix}eng").Tag = Tag
        mcp = QuickMCP("t", config={"store": {"engine": "memcache"}})
        mcp.singleton(Tag, instance=Tag())

        @mcp.tool
        async def put(store: Inject[Store]) -> int:
            await store.put("k", 1)
            return await store.get("k")

        async with Client(mcp.server) as client:
            assert (await client.call_tool("put", {})).data == 1
        assert len(Tag.seen) == 1
    finally:
        for name in [n for n in sys.modules if n.startswith(prefix)]:
            del sys.modules[name]


async def test_an_engine_that_cannot_be_built_names_the_group_and_distribution(
    tmp_path, monkeypatch
):

    from kubed.mcp import QuickMCP

    prefix = _engines_dist(
        tmp_path,
        monkeypatch,
        """
        from kubed.mcp.store import MemoryEngine

        class CacheEngine(MemoryEngine):
            def __init__(self, needs):
                pass
        """,
    )
    try:
        mcp = QuickMCP("t", config={"store": {"engine": "memcache"}})
        with pytest.raises(TypeError) as caught:
            await mcp._container.resolve(Store)
        text = str(caught.value)
        assert STORES.name in text and "kubed-memcache" in text
        assert "'needs'" in text
    finally:
        for name in [n for n in sys.modules if n.startswith(prefix)]:
            del sys.modules[name]


class _NoClient(Engine):
    """A 0.9-style engine: it never implements ``client()``."""


async def test_an_engine_without_client_names_the_contract():
    message = f"{_NoClient.__qualname__} has no client(): a stores.mcp.kubed.io engine implements client()"
    with pytest.raises(NotImplementedError, match=re.escape(message)):
        async with Store(_NoClient(), prefix="p") as store:
            await store.put("k", 1)
