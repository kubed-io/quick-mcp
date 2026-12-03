"""The store's engines, values and keys."""

from __future__ import annotations

import asyncio
import logging
import sys

import pytest

from kubed.mcp.store import Store, _masked

pytestmark = pytest.mark.unit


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


@pytest.mark.parametrize("ttl", [0, -1, float("inf"), float("nan"), True, "5"])
async def test_a_ttl_that_is_not_seconds_above_zero_is_refused(store, ttl):
    with pytest.raises(ValueError, match="ttl must be a number of seconds > 0, or None"):
        await store.put("k", 1, ttl=ttl)
    assert await store.get("k") is None


async def test_a_ttl_is_written_in_whole_seconds_of_at_least_one(store):
    await store.put("k", 1, ttl=0.2)
    assert 0 <= await store._client.ttl(store._full("k")) <= 1
    await store.put("k", 1, ttl=2.5)
    assert 2 <= await store._client.ttl(store._full("k")) <= 3
    await store.put("k", 1)
    assert await store._client.ttl(store._full("k")) == -1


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


async def test_every_key_is_written_under_the_prefix(store_url):
    async with (
        Store(store_url, prefix="pfx-one") as one,
        Store(store_url, prefix="pfx-two") as two,
    ):
        try:
            await one.put("k", 1)
            assert await two.get("k") is None
            assert await one._client.get("pfx-one:k") == b"1"
        finally:
            await one.delete("k")


async def test_two_stores_on_one_memory_url_share_records():
    async with Store("memory://shared", prefix="p") as one:
        async with (
            Store("memory://shared", prefix="p") as two,
            Store("memory://other", prefix="p") as other,
        ):
            await one.put("k", 1)
            assert await two.get("k") == 1
            assert await other.get("k") is None
        await one.put("k", 2)
        assert await one.get("k") == 2
    async with Store("memory://shared", prefix="p") as again:
        assert await again.get("k") == 2
        await again.delete("k")


async def test_a_value_that_does_not_parse_reads_as_missing(store, caplog):
    await store._client.set(store._full("k"), b"{nope")
    assert await store.get("k") is None and await store.get_many(["k"]) == [None]
    (record,) = [r for r in caplog.records if r.name == "kubed.mcp.store"]
    assert (record.levelno, record.getMessage()) == (
        logging.ERROR,
        "the store's value at 'k' is not JSON and reads as missing",
    )


@pytest.mark.parametrize(
    "url", ["http://example.com", "redis+sentinel://example.com", "memory", ""]
)
def test_an_unknown_scheme_is_refused(url):
    with pytest.raises(ValueError, match=r"unknown scheme '.*'; use memory:// or redis://"):
        Store(url, prefix="p")


@pytest.mark.parametrize("url", ["memory://", "redis://example.com:6379/0"])
def test_without_the_extra_building_a_store_names_it(monkeypatch, url):
    monkeypatch.setitem(sys.modules, "burner_redis", None)
    monkeypatch.setitem(sys.modules, "redis", None)
    monkeypatch.setitem(sys.modules, "redis.asyncio", None)
    with pytest.raises(ImportError, match=r"^the store needs kubed-mcp\[store\]$"):
        Store(url, prefix="p")


@pytest.mark.parametrize(
    ("url", "masked"),
    [
        ("memory://", "memory://"),
        (
            "redis://u:pw@cache.example.com:6379/0?password=pw",
            "redis://***@cache.example.com:6379/0?password=***",
        ),
        ("redis://token@cache.example.com", "redis://***@cache.example.com"),
        (
            "rediss://cache.example.com/0?username=me&db=1",
            "rediss://cache.example.com/0?username=***&db=1",
        ),
    ],
)
def test_a_url_is_masked_for_a_message(url, masked):
    assert _masked(url) == masked


async def test_a_refused_redis_is_unavailable_without_its_password():
    from kubed.mcp.store import StoreUnavailable

    store = Store("redis://u:secret@127.0.0.1:1/0?password=secret", prefix="p")
    with pytest.raises(StoreUnavailable) as raised:
        await store.__aenter__()
    text = str(raised.value)
    assert "127.0.0.1:1" in text and "secret" not in text
    assert raised.value.__cause__ is None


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
    assert await store._client.ttl(store._full("k")) > 50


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
    reads = []

    async def claim(who):
        async def fn(v):
            reads.append(v)
            await asyncio.sleep(0)
            return Store.KEEP if v else {"holder": who}

        return await store.update("name", fn, create=True)

    results = await asyncio.gather(*(claim(f"c{i}") for i in range(20)))
    assert reads.count(None) > 1
    assert len({r["holder"] for r in results}) == 1
    assert await store.get("name") == results[0]


async def test_update_compares_the_bytes_it_read(store):
    await store._client.set(store._full("k"), b'{"b": 1,  "a": 2}')
    calls = []
    assert await store.update("k", lambda v: calls.append(v) or {**v, "c": 3}) == {
        "a": 2,
        "b": 1,
        "c": 3,
    }
    assert len(calls) == 1


async def test_a_value_that_does_not_parse_is_replaced_only_with_create(store):
    full = store._full("k")
    await store._client.set(full, b"{nope")
    calls = []

    def fn(v):
        calls.append(v)
        return {"ok": 1}

    assert await store.update("k", fn) is None
    assert calls == []
    assert await store._client.get(full) == b"{nope"
    assert await store.update("k", fn, create=True) == {"ok": 1}
    assert calls == [None]
    assert await store.get("k") == {"ok": 1}


async def test_update_sets_the_expiry_from_ttl(store):
    await store.put("k", 1)
    await store.update("k", lambda v: v + 1, ttl=100)
    assert 0 < await store._client.ttl(store._full("k")) <= 100
    await store.update("k", lambda v: v + 1)
    assert await store._client.ttl(store._full("k")) == -1
