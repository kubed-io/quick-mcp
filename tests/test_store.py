"""The store's engines, values and keys."""

from __future__ import annotations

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
