"""``notify=`` on the Store's writes, and a waiter on the Bus."""

from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

import pytest

from kubed.mcp.bus import Bus
from kubed.mcp.store import Store, StoreConflict

pytestmark = pytest.mark.unit


@pytest.fixture
async def bus(store):
    """A ``Bus`` on the store's engine and prefix: what its ``notify=`` reaches."""
    async with Bus(store._engine, prefix=store._prefix) as entered:
        yield entered


async def test_put_notifies_only_when_asked(store, bus, bounded, silent):
    async with bus.listen("changed:k") as messages:
        await store.put("k", 1)  # the default is no message
        await store.put("k", 2, notify=True)
        assert await bounded(anext(messages)) == {"key": "k"}
        await silent(messages)  # one message, from the second put


async def test_update_notifies_after_the_write(store, bus, bounded, silent):
    await store.put("k", {"n": 1})
    async with bus.listen("changed:k") as messages:
        assert await store.update("k", lambda v: {"n": v["n"] + 1}, notify=True) == {
            "n": 2
        }
        assert await bounded(anext(messages)) == {"key": "k"}
        assert await store.get("k") == {"n": 2}  # what a woken waiter reads
        await silent(messages)  # once


async def test_delete_notifies_when_it_removed_something(store, bus, bounded):
    await store.put("k", 1)
    async with bus.listen("changed:k") as messages:
        assert await store.delete("k", notify=True) is True
        assert await bounded(anext(messages)) == {"key": "k"}


async def test_update_that_deletes_notifies(store, bus, bounded):
    await store.put("k", 1)
    async with bus.listen("changed:k") as messages:
        await store.update("k", lambda v: Store.DELETE, notify=True)
        assert await bounded(anext(messages)) == {"key": "k"}


async def test_notify_follows_only_a_write(store, bus, silent):  # Review Focus 12
    await store.put("k", [1], ttl=100)

    async def lose(v):  # another writer wins every try
        await store.put("k", [v[0] + 1])
        return [0]

    async with (
        bus.listen("changed:k") as messages,
        bus.listen("changed:absent") as absent,
    ):
        await store.update("k", lambda v: Store.KEEP, notify=True)
        await store.update(
            "absent", lambda v: {"x": 1}, notify=True
        )  # missing, no create
        assert await store.delete("absent", notify=True) is False
        assert await store.touch("k", 50) is True  # touch never notifies
        with pytest.raises(StoreConflict):
            await store.update("k", lose, notify=True)
        with pytest.raises(TypeError):
            await store.update("k", lambda v: None, notify=True)
        await silent(absent, 0.1)
        await silent(messages)


async def test_a_retried_update_notifies_once(store, bus, bounded, silent):
    await store.put("k", {"n": 1})
    seen: list = []

    async def fn(v):
        seen.append(v)
        if len(seen) == 1:
            await store.put("k", {"n": 10})
        return {"n": v["n"] + 1}

    async with bus.listen("changed:k") as messages:
        assert await store.update("k", fn, notify=True) == {"n": 11}
        assert await bounded(anext(messages)) == {"key": "k"}
        await silent(messages)


async def test_an_expiry_notifies_nobody(store, bus, bounded, silent):
    async with bus.listen("changed:k") as messages:
        await store.put("k", 1, ttl=1, notify=True)
        assert await bounded(anext(messages)) == {"key": "k"}
        await silent(messages, 1.6)  # the key lapsed; no message
    assert await store.get("k") is None


async def test_a_key_with_glob_characters_notifies_its_own_topic(store, bus, bounded):
    async with bus.listen("changed:a[1]") as messages:
        await store.put("a1", 1, notify=True)
        await store.put("a[1]", 1, notify=True)
        assert await bounded(anext(messages)) == {"key": "a[1]"}


@pytest.mark.parametrize("delay", [0, 0.01, 0.05])
async def test_wait_for_a_record_to_change(store, bus, bounded, delay):
    # A waiting server's shape: BUS-5's example, with the write landing before, during and after the
    # waiter's listen and first read.
    await store.put("task:1", {"version": 1})

    async def check():
        record = await store.get("task:1")
        return record if record["version"] > 1 else None

    waiter = asyncio.create_task(bus.wait_for("changed:task:1", check, timeout=5))
    await asyncio.sleep(delay)
    await store.update("task:1", lambda r: {**r, "version": 2}, notify=True)
    assert await bounded(waiter) == {"version": 2}


async def test_a_burst_of_notified_updates_wakes_the_waiter_for_the_last(
    store, bus, bounded
):  # Review Focus 6
    await store.put("c", {"n": 0})

    async def check():
        record = await store.get("c")
        return record if record["n"] >= 20 else None

    waiter = asyncio.create_task(bus.wait_for("changed:c", check, timeout=5))
    # One after another: 20 writers racing on one key may each lose more than the
    # update's retries on redis (StoreConflict, STO), which is not what this tests.
    for _ in range(20):
        await store.update("c", lambda r: {"n": r["n"] + 1}, notify=True)
    assert await bounded(waiter) == {"n": 20}


async def test_one_servers_notify_never_wakes_anothers_waiter(
    store, silent
):  # Review Focus 10
    other_prefix = f"other{uuid4().hex[:8]}"
    async with (
        Bus(store._engine, prefix=other_prefix) as other,
        other.listen("changed:k") as messages,
    ):
        await store.put("k", 1, notify=True)
        await silent(messages)


async def test_a_notify_that_cannot_publish_is_logged_and_the_write_stands(
    store, engine, monkeypatch, caplog
):  # Review Focus 13
    if not engine.remote:
        pytest.skip("only redis has a connection to lose")
    from redis.exceptions import ConnectionError as RedisConnectionError

    class NoPublish:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        async def publish(self, *_):
            raise RedisConnectionError("pw")

    real = await store._conn()

    async def conn():
        return NoPublish(real)

    monkeypatch.setattr(store, "_conn", conn)
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.store"):
        await store.put("k", 1, notify=True)  # no raise
    assert await store.get("k") == 1
    warnings = [r for r in caplog.records if r.name == "kubed.mcp.store"]
    assert [r.levelno for r in warnings] == [logging.WARNING]
    assert warnings[0].getMessage() == "store: notify for 'k' failed: StoreUnavailable"
    assert "pw" not in caplog.text


async def test_a_notify_that_fails_any_way_is_logged_by_type_and_the_write_stands(
    store, monkeypatch, caplog
):
    class Broken:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        async def publish(self, *_):
            raise ValueError("pw")

    real = await store._conn()

    async def conn():
        return Broken(real)

    monkeypatch.setattr(store, "_conn", conn)
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.store"):
        await store.put("k", 1, notify=True)  # no raise
    assert await store.get("k") == 1
    warnings = [r for r in caplog.records if r.name == "kubed.mcp.store"]
    assert [r.levelno for r in warnings] == [logging.WARNING]
    assert warnings[0].getMessage() == "store: notify for 'k' failed: ValueError"
    assert "pw" not in caplog.text
