"""The bus: publish, listen and wait on the store's engine."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from uuid import uuid4

import pytest

from kubed.mcp.bus import Bus
from kubed.mcp.redis import Redis, RedisSettings
from kubed.mcp.store import (
    Engine,
    MemoryEngine,
    RedisEngine,
    StoreUnavailable,
    _channel,
    _guarded,
)

pytestmark = pytest.mark.unit

HOST = "127.0.0.1"


async def _heard_by(bus, n):
    """True when a publish on ``t`` reaches at least ``n`` listeners."""
    return await bus.publish("t", 0) >= n


async def _heard_by_none(bus):
    return await bus.publish("t", 0) == 0


async def test_a_listener_hears_what_is_published_after_it_entered(bus, bounded):
    async with bus.listen("t") as messages:
        assert await bus.publish("t", {"n": 1}) == 1
        assert await bounded(anext(messages)) == {"n": 1}


@pytest.mark.parametrize(
    "value", [{"a": [1, 2.5, "é", True, None]}, [1], "s", 3, 2.5, False, {}]
)
async def test_every_json_value_arrives_as_sent(bus, bounded, value):
    async with bus.listen("t") as messages:
        await bus.publish("t", value)
        assert await bounded(anext(messages)) == value


async def test_a_publish_with_no_listener_returns_zero_and_keeps_nothing(
    bus,
):  # Review Focus 7
    assert await bus.publish("t", 1) == 0
    assert await bus.wait("t", timeout=0.3) is None


async def test_a_listener_that_started_after_never_hears_it(bus, bounded):
    await bus.publish("t", "before")
    async with bus.listen("t") as messages:
        await bus.publish("t", "after")
        assert await bounded(anext(messages)) == "after"


async def test_messages_arrive_once_and_in_order(bus, bounded):
    async with bus.listen("t") as messages:
        for n in range(20):
            assert await bus.publish("t", n) == 1
        assert [await bounded(anext(messages)) for _ in range(20)] == list(range(20))
        assert await bus.publish("t", "end") == 1
        assert await bounded(anext(messages)) == "end"  # nothing was delivered twice


async def test_every_listener_hears_every_message(bus, bounded):
    async with bus.listen("t") as a, bus.listen("t") as b:
        assert await bus.publish("t", 1) == 2
        assert await bounded(anext(a)) == await bounded(anext(b)) == 1


async def test_a_listener_that_is_not_read_never_blocks_another(
    bus, bounded
):  # Review Focus 11
    async with bus.listen("t") as slow, bus.listen("t") as busy:
        for n in range(200):
            await bus.publish("t", n)
        assert [await bounded(anext(busy)) for _ in range(200)] == list(range(200))
        assert [await bounded(anext(slow)) for _ in range(200)] == list(range(200))


async def test_topics_are_separate(bus, silent):
    async with bus.listen("a") as messages:
        assert await bus.publish("b", 1) == 0
        await silent(messages)


@pytest.mark.parametrize("topic", ["a*", "a?", "a[1]", "a\\b"])
async def test_a_topic_is_literal_not_a_glob(bus, bounded, topic):
    async with bus.listen(topic) as messages:
        assert await bus.publish("a", 1) == 0 and await bus.publish("ab", 1) == 0
        assert await bus.publish(topic, 2) == 1
        assert await bounded(anext(messages)) == 2


async def test_two_prefixes_never_cross(engine, silent):  # Review Focus 10
    async with (
        Bus(engine, prefix=f"a{uuid4().hex[:8]}") as one,
        Bus(engine, prefix=f"b{uuid4().hex[:8]}") as two,
        two.listen("t") as messages,
    ):
        assert await one.publish("t", 1) == 0
        await silent(messages)


async def test_two_buses_on_one_engine_and_prefix_hear_each_other(engine, bounded):
    prefix = f"t{uuid4().hex[:12]}"  # two replicas
    async with (
        Bus(engine, prefix=prefix) as one,
        Bus(engine, prefix=prefix) as two,
        two.listen("t") as messages,
    ):
        assert await one.publish("t", {"from": "one"}) == 1
        assert await bounded(anext(messages)) == {"from": "one"}


async def test_the_channel_is_under_the_prefix_and_the_bus_infix(bus):
    assert bus._channel("changed:k") == f"{bus._prefix}:bus:changed:k"
    assert _channel("p", "t") == "p:bus:t"


async def test_a_publish_right_after_entering_is_heard(bus, bounded):  # Review Focus 6
    # The subscription is on its own connection and the publish on another: a listen that
    # did not wait for the server's confirmation would sometimes publish to nobody.
    for n in range(50):
        async with bus.listen("t") as messages:
            assert await bus.publish("t", n) == 1
            assert await bounded(anext(messages)) == n


@pytest.mark.parametrize(
    "message", [(1, 2), {1: "a"}, float("nan"), {"a": object()}, None, b"x", {1}]
)
async def test_publish_refuses_what_json_does_not_read_back_equal(bus, silent, message):
    async with bus.listen("t") as messages:
        with pytest.raises(TypeError, match="the message for 't' is not a JSON value"):
            await bus.publish("t", message)
        await silent(messages, 0.1)


@pytest.mark.parametrize("topic", ["", " a", "a b", "a\tb", "a\nb", "a\x00b", "a\x7fb"])
async def test_a_topic_with_whitespace_or_a_control_character_is_refused(bus, topic):
    text = "bus topic .* is empty or holds whitespace or a control character"
    with pytest.raises(ValueError, match=text):
        await bus.publish(topic, 1)
    with pytest.raises(ValueError, match=text):
        await bus.wait(topic, timeout=0)
    with pytest.raises(ValueError, match=text):
        async with bus.listen(topic):
            pass


async def test_a_topic_that_is_not_a_string_is_a_type_error(bus):
    with pytest.raises(TypeError, match=r"^bus topic must be a str; got 3$"):
        await bus.publish(3, 1)


@pytest.mark.parametrize("seconds", [-1, float("nan"), float("inf"), True, "1", None])
async def test_wait_refuses_a_timeout_that_is_not_a_bounded_number(bus, seconds):
    with pytest.raises(
        ValueError, match=r"^timeout must be a number of seconds >= 0; got "
    ):
        await bus.wait("t", timeout=seconds)


async def test_wait_returns_the_next_message_or_none(bus, bounded, within):
    waiter = asyncio.create_task(bus.wait("t", timeout=5))
    # publish until the waiter has subscribed: 0 means nobody was listening yet, nothing was sent
    assert await within(lambda: bus.publish("t", 7)) >= 1
    assert await bounded(waiter) == 7
    assert await bus.wait("t", timeout=0.2) is None


async def test_a_payload_that_is_not_json_is_skipped_and_logged_once(
    bus, bounded, caplog
):
    async with bus.listen("t") as messages:
        raw = (await bus._engine.client()).publish
        assert await raw(bus._channel("t"), b"{nope") == 1
        assert await raw(bus._channel("t"), b"{nope") == 1
        await bus.publish("t", "ok")
        assert await bounded(anext(messages)) == "ok"
    (record,) = [r for r in caplog.records if r.name == "kubed.mcp.bus"]
    assert (record.levelno, record.getMessage()) == (
        logging.ERROR,
        "the bus's message on 't' is not JSON and is skipped",
    )


async def test_a_cancelled_listener_leaves_no_subscription(
    bus, within
):  # Review Focus 8
    async def listen():
        async with bus.listen("t") as messages:
            async for _ in messages:  # reads for ever
                pass

    tasks = [asyncio.create_task(listen()) for _ in range(10)]
    assert await within(lambda: _heard_by(bus, 10))  # all ten subscribed
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert await within(lambda: _heard_by_none(bus))  # the server has no listener left


async def test_an_exception_in_the_block_leaves_no_subscription(bus, within):
    with pytest.raises(RuntimeError, match="boom"):
        async with bus.listen("t"):
            raise RuntimeError("boom")
    assert await within(lambda: _heard_by_none(bus))


async def test_an_iterator_after_its_block_has_exited_ends(bus):
    async with bus.listen("t") as messages:
        pass
    with pytest.raises(StopAsyncIteration):
        await anext(messages)


async def test_the_waits_never_use_the_stores_pool(
    engine, store, bounded, monkeypatch
):  # Review Focus 9
    asked: list[tuple[str, object]] = []

    inside: list[int] = []  # a default subscriber() calls client(): not the bus's ask

    def recorded(name, original):
        async def ask():
            nested = bool(inside)
            inside.append(1)
            try:
                result = await original()
            finally:
                inside.pop()
            if not nested:
                asked.append((name, result))
            return result

        return ask

    theirs = await store._conn()  # outside the recorded window
    monkeypatch.setattr(engine, "client", recorded("client", engine.client))
    monkeypatch.setattr(engine, "subscriber", recorded("subscriber", engine.subscriber))
    async with Bus(engine, prefix="p") as bus, bus.listen("t") as messages:
        assert await bus.publish("t", 1) == 1
        assert await bounded(anext(messages)) == 1
    assert [name for name, _ in asked] == ["subscriber", "client"]
    (_, waiting), (_, commanding) = asked
    assert commanding is theirs
    if not engine.remote:
        # one burner-redis per loop, so a Store's notify reaches a Bus
        assert waiting is theirs
    else:
        assert waiting is not theirs
        assert waiting.connection_pool is not theirs.connection_pool


class _Fake:
    """A client whose ``pubsub()`` is ``mute``; ``Bus`` reaches its client only through it."""

    def __init__(self, mute):
        self._mute = mute

    def pubsub(self, **_):
        return self._mute


class _Mute:
    """A ``PubSub`` that takes a subscription and never confirms it."""

    closed = False

    async def subscribe(self, *_):
        pass

    async def unsubscribe(self, *_):
        pass

    async def get_message(self, **_):
        await asyncio.sleep(0.01)

    async def aclose(self):
        self.closed = True


async def test_a_subscription_the_server_never_confirms_is_store_unavailable(
    bus, monkeypatch
):
    import kubed.mcp.bus as module

    mute = _Mute()
    monkeypatch.setattr(module, "_SUBSCRIBE_TIMEOUT", 0.2)

    async def subscriber():
        return _Fake(mute)

    monkeypatch.setattr(bus._engine, "subscriber", subscriber)
    with pytest.raises(
        StoreUnavailable, match=r"^the bus at .* can't be reached: TimeoutError$"
    ):
        async with bus.listen("t"):
            pass
    assert mute.closed


async def test_a_lost_connection_is_store_unavailable(
    bus, engine, monkeypatch, caplog
):  # Review Focus 13
    if not engine.remote:
        pytest.skip("only redis has a connection to lose")
    from redis.exceptions import ConnectionError as RedisConnectionError

    class Lost(_Mute):
        confirmed = False

        async def get_message(self, **_):
            if not self.confirmed:
                self.confirmed = True
                return {
                    "type": "subscribe",
                    "pattern": None,
                    "channel": b"c",
                    "data": 1,
                }
            raise RedisConnectionError("pw")

    lost = Lost()

    async def subscriber():
        return _Fake(lost)

    monkeypatch.setattr(bus._engine, "subscriber", subscriber)
    with pytest.raises(StoreUnavailable) as raised:
        async with bus.listen("t") as messages:
            await anext(messages)
    assert str(raised.value).startswith("the bus at ")
    assert str(raised.value).endswith("can't be reached: ConnectionError")
    assert "pw" not in str(raised.value) and "pw" not in caplog.text
    assert lost.closed


class _Remote(Engine):
    """A remote engine with no client of its own: for the guard, or with ``subscriber`` patched."""

    remote = True

    @property
    def where(self) -> str:
        return "h:1"


class _Asked(MemoryEngine):
    """A remote-looking engine that records which client each call asked for."""

    remote = True

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def client(self):
        self.asked.append("client")
        return await MemoryEngine.client(self)

    async def subscriber(self):
        self.asked.append("subscriber")
        return await MemoryEngine.client(self)

    @property
    def where(self) -> str:
        return "h:1"


async def test_a_bus_on_the_redis_engine_asks_the_resources_clients(
    bounded,
):  # BUS-8, BUS-9
    engine = _Asked()
    async with Bus(engine, prefix=f"t{uuid4().hex[:12]}") as bus:
        assert engine.asked == []  # entering asks for no client
        assert await bus.publish("t", 1) == 0
        assert engine.asked == ["client"]
        engine.asked.clear()
        async with bus.listen("t") as messages:
            assert engine.asked == ["subscriber"]
            assert await bus.publish("t", 2) == 1
            assert engine.asked == ["subscriber", "client"]
            assert await bounded(anext(messages)) == 2
        engine.asked.clear()
        assert await bus.wait("t", timeout=0.1) is None
        assert engine.asked == ["subscriber"]
        engine.asked.clear()
        assert await bus.wait_for("t", lambda: None, timeout=0.1) is None
        assert engine.asked == ["subscriber"]


async def test_a_full_subscriber_pool_says_the_bus_has_no_free_connection(
    monkeypatch,
):  # Review Focus 2
    from redis.exceptions import MaxConnectionsError

    class _Full(_Mute):
        async def subscribe(self, *_):
            raise MaxConnectionsError("Too many connections")

    full = _Full()
    engine = _Remote()

    async def subscriber():
        return _Fake(full)

    monkeypatch.setattr(engine, "subscriber", subscriber)
    with pytest.raises(StoreUnavailable) as raised:
        async with Bus(engine, prefix="p") as bus, bus.listen("t"):
            pass
    assert (
        str(raised.value) == "the bus at h:1 has no free connection: the pool is full"
    )
    assert raised.value.__cause__ is None
    assert full.closed
    assert not bus._listeners


async def test_an_unreachable_redis_fails_the_bus_at_its_first_call_not_its_entry(
    caplog,
):  # Review Focus 1
    redis = Redis(RedisSettings(host=HOST, port=1, username="u", password="s3cret"))
    text = f"the bus at {HOST}:1 can't be reached: ConnectionError"
    try:
        async with Bus(RedisEngine(redis), prefix="p") as bus:
            with pytest.raises(StoreUnavailable) as published:
                await bus.publish("t", 1)
            with pytest.raises(StoreUnavailable) as listened:
                async with bus.listen("t"):
                    pass
        for raised in (published, listened):
            assert str(raised.value) == text
            assert raised.value.__cause__ is None
            assert "s3cret" not in str(raised.value)
        assert "s3cret" not in caplog.text
    finally:
        await redis.aclose()


async def test_open_waits_cannot_starve_the_store(
    engine, store
):  # BUS-9, Review Focus 2 (CI only)
    if not engine.remote:
        pytest.skip("only redis has a pool of its own")
    (await engine.subscriber()).connection_pool.max_connections = 2
    async with (
        Bus(engine, prefix=store._prefix) as bus,
        bus.listen("a"),
        bus.listen("b"),
    ):
        with pytest.raises(
            StoreUnavailable,
            match=r"^the bus at .* has no free connection: the pool is full$",
        ):
            async with bus.listen("c"):
                pass
        await store.put("k", 1)
        assert await store.get("k") == 1
        assert await bus.publish("a", 1) == 1


async def test_a_full_pool_says_no_free_connection():
    from redis.exceptions import MaxConnectionsError

    with pytest.raises(StoreUnavailable) as raised:
        async with _guarded(_Remote(), "store"):
            raise MaxConnectionsError("Too many connections")
    text = str(raised.value)
    assert "no free connection" in text
    assert "max_connections" not in text and "can't be reached" not in text


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(MemoryEngine, id="memory"),
        pytest.param(lambda: RedisEngine(Redis(RedisSettings())), id="redis"),
    ],
)
def test_without_the_extra_building_a_bus_names_it(monkeypatch, factory):
    monkeypatch.setitem(sys.modules, "burner_redis", None)
    monkeypatch.setitem(sys.modules, "redis", None)
    monkeypatch.setitem(sys.modules, "redis.asyncio", None)
    with pytest.raises(ImportError, match=r"^the store needs kubed-mcp\[store\]$"):
        Bus(factory(), prefix="p")


def test_importing_the_bus_imports_no_engine():
    code = (
        "import sys, kubed.mcp.bus\n"
        "bad = [m for m in ('redis', 'burner_redis', 'docket', 'fastmcp_tasks') if m in sys.modules]\n"
        "assert not bad, bad"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


async def test_wait_for_returns_a_value_the_check_already_has(bus):
    async def check():
        return {"v": 1}

    assert await bus.wait_for("t", check, timeout=5) == {"v": 1}


async def test_a_sync_check_is_allowed(bus):
    assert await bus.wait_for("t", lambda: "now", timeout=5) == "now"


async def test_wait_for_returns_none_after_the_timeout_and_checks_once(bus):
    calls: list[int] = []
    started = asyncio.get_running_loop().time()
    assert await bus.wait_for("t", lambda: calls.append(1), timeout=0.3) is None
    assert 0.25 <= asyncio.get_running_loop().time() - started < 2
    assert calls == [1]


async def test_a_zero_timeout_checks_once_and_does_not_wait(bus):
    calls: list[int] = []
    assert await bus.wait_for("t", lambda: calls.append(1), timeout=0) is None
    assert calls == [1]


async def test_wait_for_checks_again_after_each_message(bus, bounded, within):
    state: dict = {"v": None}
    checks: list = []

    def check():
        checks.append(state["v"])
        return state["v"]

    waiter = asyncio.create_task(bus.wait_for("t", check, timeout=5))
    await within(lambda: len(checks) == 1)  # listening, and the first check is done
    assert (
        await bus.publish("t", 1) == 1
    )  # a message with no change: checked again, still None
    await within(lambda: len(checks) == 2)
    state["v"] = "done"
    await bus.publish("t", 2)
    assert await bounded(waiter) == "done"
    assert len(checks) == 3


async def test_wait_for_does_not_reset_its_deadline_per_message(bus):
    async def chatter():
        for _ in range(12):
            await asyncio.sleep(0.15)
            await bus.publish("t", 1)  # never changes what check sees

    noise = asyncio.create_task(chatter())
    started = asyncio.get_running_loop().time()
    try:
        assert await bus.wait_for("t", lambda: None, timeout=0.5) is None
        assert asyncio.get_running_loop().time() - started < 1.0
    finally:
        noise.cancel()


async def test_a_change_after_the_check_read_is_not_missed(bus):  # Review Focus 6
    # The classic lost wakeup: the state is read, then it changes and is announced, then the
    # waiter waits. The first check reads the old state and, before it returns, the change lands
    # and is published; the listener, entered before the check, holds the message.
    state = {"v": None}
    calls: list[int] = []

    async def check():
        seen = state["v"]
        calls.append(1)
        if len(calls) == 1:
            state["v"] = "new"
            assert await bus.publish("t", {"key": "t"}) == 1
        return seen

    started = asyncio.get_running_loop().time()
    assert await bus.wait_for("t", check, timeout=4) == "new"
    assert asyncio.get_running_loop().time() - started < 2  # woken, not timed out
    assert len(calls) == 2


async def test_a_change_before_wait_for_is_found_by_the_first_check_without_a_message(
    bus,
):
    state = {"v": "already"}
    started = asyncio.get_running_loop().time()
    assert await bus.wait_for("t", lambda: state["v"], timeout=4) == "already"
    assert asyncio.get_running_loop().time() - started < 1


async def test_every_waiter_wakes_on_one_publish(bus, bounded, within):
    state = {"v": None}
    checks = [0, 0, 0]

    def check(i):
        checks[i] += 1
        return state["v"]

    waiters = [
        asyncio.create_task(bus.wait_for("t", lambda i=i: check(i), timeout=5))
        for i in range(3)
    ]
    # Each waiter's first check proves it is listening. Probing with publishes instead left
    # messages in flight that woke a waiter after the state changed, before the counted one.
    await within(lambda: all(checks))
    state["v"] = "go"
    assert await bus.publish("t", 1) == 3
    assert await bounded(asyncio.gather(*waiters)) == ["go", "go", "go"]
    assert checks == [2, 2, 2]  # each woke on that one publish


async def test_a_waiter_on_another_bus_wakes(
    engine, bounded, within
):  # BUS-6: a replica's change
    prefix = f"t{uuid4().hex[:12]}"
    state: dict = {"v": None}
    checks: list[int] = []

    def check():
        checks.append(1)
        return state["v"]

    async with Bus(engine, prefix=prefix) as here, Bus(engine, prefix=prefix) as there:
        waiter = asyncio.create_task(here.wait_for("t", check, timeout=5))
        await within(lambda: checks)  # it is listening and has read None
        state["v"] = "changed"
        assert await there.publish("t", 1) == 1
        assert await bounded(waiter) == "changed"
        assert len(checks) == 2


@pytest.mark.parametrize("how", ["value", "timeout", "raises"])
async def test_wait_for_closes_its_listener_however_it_ends(
    bus, within, how
):  # Review Focus 8
    def check():
        if how == "raises":
            raise ValueError("boom")
        return "v" if how == "value" else None

    if how == "raises":
        with pytest.raises(ValueError, match="boom"):
            await bus.wait_for("t", check, timeout=5)
    else:
        assert await bus.wait_for("t", check, timeout=0.1) == (
            "v" if how == "value" else None
        )
    assert await within(lambda: _heard_by_none(bus))


async def test_a_cancelled_wait_for_leaves_no_listener(bus, within):  # Review Focus 8
    started: list[int] = []
    waiters = [
        asyncio.create_task(bus.wait_for("t", lambda: started.append(1), timeout=5))
        for _ in range(10)
    ]
    await within(lambda: len(started) == 10)
    for waiter in waiters:
        waiter.cancel()
    await asyncio.gather(*waiters, return_exceptions=True)
    assert await within(lambda: _heard_by_none(bus))


@pytest.mark.parametrize("seconds", [-1, float("nan"), float("inf"), True, "1", None])
async def test_wait_for_refuses_a_timeout_that_is_not_a_bounded_number(bus, seconds):
    calls: list[int] = []
    with pytest.raises(
        ValueError, match=r"^timeout must be a number of seconds >= 0; got "
    ):
        await bus.wait_for("t", lambda: calls.append(1), timeout=seconds)
    assert calls == []  # refused before it listened or checked


async def test_a_timeout_too_big_for_a_float_is_a_value_error(bus):
    with pytest.raises(
        ValueError, match=r"^timeout must be a number of seconds >= 0; got "
    ):
        await bus.wait_for("t", lambda: None, timeout=10**400)


async def test_a_listen_or_wait_for_on_a_closed_bus_opens_nothing(engine):
    from kubed.mcp.bus import Bus

    async with Bus(engine, prefix=f"t{uuid4().hex[:12]}") as closing:
        pass
    calls = []
    assert (
        await asyncio.wait_for(
            closing.wait_for("t", lambda: calls.append(1), timeout=60), 5
        )
        is None
    )
    assert calls == []
    async with closing.listen("t") as messages:
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(messages), 5)
    assert not closing._listeners
