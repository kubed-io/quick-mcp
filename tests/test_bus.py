"""The bus: publish, listen and wait on the store's URL."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from uuid import uuid4

import pytest

from kubed.mcp.bus import Bus
from kubed.mcp.store import StoreUnavailable, _channel

pytestmark = pytest.mark.unit


async def _heard_by(bus, n):
    """True when a publish on ``t`` reaches at least ``n`` listeners."""
    return await bus.publish("t", 0) >= n


async def _heard_by_none(bus):
    return await bus.publish("t", 0) == 0


async def test_a_listener_hears_what_is_published_after_it_entered(bus, bounded):
    async with bus.listen("t") as messages:
        assert await bus.publish("t", {"n": 1}) == 1
        assert await bounded(anext(messages)) == {"n": 1}


@pytest.mark.parametrize("value", [{"a": [1, 2.5, "é", True, None]}, [1], "s", 3, 2.5, False, {}])
async def test_every_json_value_arrives_as_sent(bus, bounded, value):
    async with bus.listen("t") as messages:
        await bus.publish("t", value)
        assert await bounded(anext(messages)) == value


async def test_a_publish_with_no_listener_returns_zero_and_keeps_nothing(bus):  # Review Focus 7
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


async def test_a_listener_that_is_not_read_never_blocks_another(bus, bounded):  # Review Focus 11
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


async def test_two_prefixes_never_cross(store_url, silent):  # Review Focus 10
    async with (
        Bus(store_url, prefix=f"a{uuid4().hex[:8]}") as one,
        Bus(store_url, prefix=f"b{uuid4().hex[:8]}") as two,
        two.listen("t") as messages,
    ):
        assert await one.publish("t", 1) == 0
        await silent(messages)


async def test_two_buses_on_one_url_and_prefix_hear_each_other(store_url, bounded):
    prefix = f"t{uuid4().hex[:12]}"  # two replicas
    async with (
        Bus(store_url, prefix=prefix) as one,
        Bus(store_url, prefix=prefix) as two,
        two.listen("t") as messages,
    ):
        assert await one.publish("t", {"from": "one"}) == 1
        assert await bounded(anext(messages)) == {"from": "one"}


async def test_the_channel_is_under_the_prefix_and_the_bus_infix(bus):
    assert bus._channel("changed:k") == f"{bus._store._prefix}:bus:changed:k"
    assert _channel("p", "t") == "p:bus:t"


async def test_a_publish_right_after_entering_is_heard(bus, bounded):  # Review Focus 6
    # The subscription is on its own connection and the publish on another: a listen that
    # did not wait for the server's confirmation would sometimes publish to nobody.
    for n in range(50):
        async with bus.listen("t") as messages:
            assert await bus.publish("t", n) == 1
            assert await bounded(anext(messages)) == n


@pytest.mark.parametrize("message", [(1, 2), {1: "a"}, float("nan"), {"a": object()}, None, b"x", {1}])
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
    with pytest.raises(ValueError, match=r"^timeout must be a number of seconds >= 0; got "):
        await bus.wait("t", timeout=seconds)


async def test_wait_returns_the_next_message_or_none(bus, bounded, within):
    waiter = asyncio.create_task(bus.wait("t", timeout=5))
    # publish until the waiter has subscribed: 0 means nobody was listening yet, nothing was sent
    assert await within(lambda: bus.publish("t", 7)) >= 1
    assert await bounded(waiter) == 7
    assert await bus.wait("t", timeout=0.2) is None


async def test_a_payload_that_is_not_json_is_skipped_and_logged_once(bus, bounded, caplog):
    async with bus.listen("t") as messages:
        raw = bus._client.publish
        assert await raw(bus._channel("t"), b"{nope") == 1
        assert await raw(bus._channel("t"), b"{nope") == 1
        await bus.publish("t", "ok")
        assert await bounded(anext(messages)) == "ok"
    (record,) = [r for r in caplog.records if r.name == "kubed.mcp.bus"]
    assert (record.levelno, record.getMessage()) == (
        logging.ERROR, "the bus's message on 't' is not JSON and is skipped")


async def test_a_cancelled_listener_leaves_no_subscription(bus, within):  # Review Focus 8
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


async def test_the_bus_never_uses_the_stores_client(store_url, store):  # Review Focus 9
    async with Bus(store_url, prefix="p") as bus:
        if store_url == "memory://":
            # one engine per URL and loop, so a Store's notify reaches a Bus
            assert bus._client is store._client
        else:
            assert bus._client is not store._client
            assert bus._client.connection_pool is not store._client.connection_pool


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


async def test_a_subscription_the_server_never_confirms_is_store_unavailable(bus, monkeypatch):
    import kubed.mcp.bus as module

    mute = _Mute()
    monkeypatch.setattr(module, "_SUBSCRIBE_TIMEOUT", 0.2)
    monkeypatch.setattr(bus._store, "_client", _Fake(mute))
    with pytest.raises(StoreUnavailable, match=r"^the store at .* can't be reached: TimeoutError$"):
        async with bus.listen("t"):
            pass
    assert mute.closed


async def test_a_lost_connection_is_store_unavailable(bus, store_url, monkeypatch, caplog):  # Review Focus 13
    if store_url == "memory://":
        pytest.skip("only redis:// has a connection to lose")
    from redis.exceptions import ConnectionError as RedisConnectionError

    class Lost(_Mute):
        confirmed = False

        async def get_message(self, **_):
            if not self.confirmed:
                self.confirmed = True
                return {"type": "subscribe", "pattern": None, "channel": b"c", "data": 1}
            raise RedisConnectionError("pw")

    lost = Lost()
    monkeypatch.setattr(bus._store, "_client", _Fake(lost))
    with pytest.raises(StoreUnavailable) as raised:
        async with bus.listen("t") as messages:
            await anext(messages)
    assert str(raised.value).endswith("can't be reached: ConnectionError")
    assert "pw" not in str(raised.value) and "pw" not in caplog.text
    assert lost.closed


@pytest.mark.parametrize("url", ["memory://", "redis://example.com:6379/0"])
def test_without_the_extra_building_a_bus_names_it(monkeypatch, url):
    monkeypatch.setitem(sys.modules, "burner_redis", None)
    monkeypatch.setitem(sys.modules, "redis", None)
    monkeypatch.setitem(sys.modules, "redis.asyncio", None)
    with pytest.raises(ImportError, match=r"^the store needs kubed-mcp\[store\]$"):
        Bus(url, prefix="p")


@pytest.mark.parametrize("url", ["http://example.com", "memory"])
def test_an_unknown_scheme_is_refused(url):
    with pytest.raises(ValueError, match=r"unknown scheme '.*'; use memory:// or redis://"):
        Bus(url, prefix="p")


def test_importing_the_bus_imports_no_engine():
    code = (
        "import sys, kubed.mcp.bus\n"
        "bad = [m for m in ('redis', 'burner_redis', 'docket', 'fastmcp_tasks') if m in sys.modules]\n"
        "assert not bad, bad"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)
