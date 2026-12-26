"""The Inbox: send, take, ack and delete, on both engines (QUE-4 to QUE-6, QUE-11)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import time
from uuid import uuid4

import pytest

from kubed.mcp.queue import Inbox
from kubed.mcp.redis import Redis, RedisSettings
from kubed.mcp.store import MemoryEngine, RedisEngine, StoreUnavailable

pytestmark = pytest.mark.unit

VALUES = [
    0,
    1,
    -3,
    "text",
    "",
    "é ✓",
    True,
    False,
    [],
    [1, "a", None],
    {},
    {"a": {"b": [1, 2]}},
    1.5,
]


async def test_send_returns_a_str_id_and_take_returns_it_with_the_message(inbox):
    sent = await inbox.send("a", {"n": 1})
    assert isinstance(sent, str)
    assert await inbox.take("a", reader="r") == [(sent, {"n": 1})]


@pytest.mark.parametrize("value", VALUES)
async def test_every_json_value_arrives_as_sent(inbox, value):
    await inbox.send("a", value)
    ((_, got),) = await inbox.take("a", reader="r")
    assert got == value and type(got) is type(value)


@pytest.mark.parametrize(
    "value", [None, {1}, float("nan"), b"x", (1, 2), {"a": object()}]
)
async def test_send_refuses_what_json_does_not_read_back_equal(inbox, value):
    with pytest.raises(TypeError, match="the message for 'a' is not a JSON value"):
        await inbox.send("a", value)
    assert await inbox.take("a", reader="r") == []


async def test_messages_come_oldest_first_and_each_is_given_once(inbox):
    ids = [await inbox.send("a", n) for n in range(5)]
    first = await inbox.take("a", reader="r", count=2)
    assert first == [(ids[0], 0), (ids[1], 1)]
    second = await inbox.take("a", reader="other", count=10)
    assert second == [(ids[2], 2), (ids[3], 3), (ids[4], 4)]
    assert await inbox.take("a", reader="r") == []
    assert await inbox.take("a", reader="other") == []


async def test_boxes_and_inboxes_on_other_prefixes_are_apart(inbox, engine):
    other = Inbox(engine, prefix=f"t{uuid4().hex[:12]}")
    try:
        await inbox.send("a", 1)
        await other.send("a", "other")
        await inbox.send("b", 2)
        assert [m for _, m in await inbox.take("a", reader="r")] == [1]
        assert [m for _, m in await other.take("a", reader="r")] == ["other"]
        assert [m for _, m in await inbox.take("b", reader="r")] == [2]
    finally:
        await other.delete("a")


async def test_ack_removes_what_it_counts_and_the_message_is_not_given_again(inbox):
    ids = [await inbox.send("a", n) for n in range(3)]
    await inbox.take("a", reader="r", count=2)
    assert await inbox.ack("a", ids[:2]) == 2
    assert await inbox.ack("a", ids[:2]) == 0
    assert [m for _, m in await inbox.take("a", reader="r")] == [2]


async def test_a_message_acknowledged_before_any_take_is_never_given(inbox):
    first = await inbox.send("a", 1)
    await inbox.send("a", 2)
    assert await inbox.ack("a", [first]) == 1
    assert [m for _, m in await inbox.take("a", reader="r")] == [2]


async def test_ack_of_an_unknown_id_or_nothing_is_zero(inbox):
    await inbox.send("a", 1)
    assert await inbox.ack("a", ["1-1"]) == 0
    assert await inbox.ack("a", []) == 0
    assert await inbox.ack("never", ["1-1"]) == 0
    assert len(await inbox.take("a", reader="r")) == 1


async def test_max_len_keeps_the_newest(inbox):
    for n in range(5):
        await inbox.send("a", n, max_len=3)
    assert [m for _, m in await inbox.take("a", reader="r")] == [2, 3, 4]
    assert inspect.signature(Inbox.send).parameters["max_len"].default == 10_000


async def test_delete_removes_the_box_and_a_send_after_it_works(inbox):
    await inbox.send("a", 1)
    assert await inbox.delete("a") is True
    assert await inbox.delete("a") is False
    assert await inbox.take("a", reader="r") == []
    await inbox.send("a", 2)
    assert [m for _, m in await inbox.take("a", reader="r")] == [2]


async def test_a_delete_after_a_take_removes_the_group_too(inbox):
    await inbox.send("a", 1)
    await inbox.take("a", reader="r")
    assert await inbox.delete("a") is True
    await inbox.send("a", 2)
    assert [m for _, m in await inbox.take("a", reader="r")] == [2]


async def test_a_take_on_a_box_never_sent_to_is_empty_and_makes_nothing(inbox, engine):
    assert await inbox.take("nobody", reader="r") == []
    client = await engine.client()
    assert await client.exists(inbox._key("nobody")) == 0
    await inbox.send("nobody", 1)
    assert [m for _, m in await inbox.take("nobody", reader="r")] == [1]


async def _ttl(engine, inbox, box):
    """The box's remaining TTL in whole seconds (burner-redis floors, Redis rounds), -1
    without one."""
    return await (await engine.client()).ttl(inbox._key(box))


async def test_a_send_with_a_ttl_expires_the_box_and_every_send_refreshes_it(
    inbox, engine
):
    await inbox.send("a", 1, ttl=2)
    assert 0 <= await _ttl(engine, inbox, "a") <= 2
    await asyncio.sleep(1.1)
    assert 0 <= await _ttl(engine, inbox, "a") <= 1
    await inbox.send("a", 2, ttl=3)
    assert 2 <= await _ttl(engine, inbox, "a") <= 3


async def test_a_send_without_a_ttl_leaves_the_ttl_in_place(inbox, engine):
    await inbox.send("a", 1, ttl=100)
    await inbox.send("a", 2)
    assert 90 < await _ttl(engine, inbox, "a") <= 100
    await inbox.send("b", 1)
    assert await _ttl(engine, inbox, "b") == -1


async def test_a_ttl_is_rounded_up_to_whole_seconds_and_at_least_one(inbox, engine):
    await inbox.send("a", 1, ttl=0.2)
    assert 0 <= await _ttl(engine, inbox, "a") <= 1
    assert await (await engine.client()).exists(inbox._key("a")) == 1
    await inbox.send("b", 1, ttl=2.5)
    assert 2 <= await _ttl(engine, inbox, "b") <= 3


async def test_a_box_is_gone_after_its_ttl(inbox, engine):
    await inbox.send("a", 1, ttl=1)
    await asyncio.sleep(2.5)
    assert await inbox.size("a") == 0
    assert await inbox.take("a", reader="r") == []
    assert await (await engine.client()).exists(inbox._key("a")) == 0


@pytest.mark.parametrize(
    "ttl",
    [0, -1, True, False, float("nan"), float("inf"), 10**400, 2**53 + 1, "1", 0.0],
)
async def test_a_bad_ttl_is_a_value_error_before_any_call(ttl):
    with pytest.raises(ValueError, match="ttl"):
        await Inbox(_Never(), prefix="p").send("a", 1, ttl=ttl)


async def test_a_message_past_its_max_age_is_never_taken_and_a_take_removes_it(inbox):
    await inbox.send("a", "old", max_age=0.3)
    fresh = await inbox.send("a", "fresh", max_age=60)
    await asyncio.sleep(0.5)
    assert await inbox.take("a", reader="r") == [(fresh, "fresh")]
    assert await inbox.pending("a", "r") == [fresh]
    assert await inbox.size("a") == 1


async def test_a_message_past_its_max_age_is_never_retaken_and_a_retake_removes_it(
    inbox,
):
    await inbox.send("a", "old", max_age=0.4)
    held = await inbox.send("a", "held")
    assert len(await inbox.take("a", reader="r", count=2)) == 2
    await asyncio.sleep(0.6)
    assert await inbox.retake("a", reader="other", idle=0) == [(held, "held")]
    assert await inbox.pending("a", "r") == []
    assert await inbox.pending("a", "other") == [held]
    assert await inbox.size("a") == 1


async def test_a_peek_skips_a_message_past_its_max_age_and_leaves_it(inbox):
    await inbox.send("a", "old", max_age=0.3)
    kept = await inbox.send("a", "kept")
    await asyncio.sleep(0.5)
    assert await inbox.peek("a", 10) == [(kept, "kept")]
    assert await inbox.peek("a", 1) == [(kept, "kept")]
    assert await inbox.size("a") == 2


async def test_a_send_with_a_max_age_drops_every_older_message_taken_or_not(inbox):
    first = await inbox.send("a", 1)
    await inbox.send("a", 2)
    await inbox.take("a", reader="r", count=1)
    await asyncio.sleep(0.5)
    last = await inbox.send("a", 3, max_age=0.3)
    assert await inbox.size("a") == 1
    assert await inbox.peek("a", 10) == [(last, 3)]
    assert await inbox.take("a", reader="r") == [(last, 3)]
    assert first in await inbox.pending("a", "r")


async def test_a_send_never_drops_the_message_it_sends(inbox):
    await inbox.send("a", 1, max_age=0.0001)
    await inbox.send("a", 2, max_age=0.0001)
    assert await inbox.size("a") >= 1


async def test_a_message_within_its_max_age_is_given_as_any_other(inbox):
    sent = await inbox.send("a", 1, max_age=60)
    assert await inbox.peek("a", 1) == [(sent, 1)]
    assert await inbox.take("a", reader="r") == [(sent, 1)]
    assert await inbox.retake("a", reader="other", idle=0) == [(sent, 1)]


async def test_a_waiting_take_skips_a_message_past_its_age_and_waits_for_a_new_one(
    inbox, bounded
):
    await inbox.send("a", "old", max_age=0.2)
    await asyncio.sleep(0.4)

    async def later():
        await asyncio.sleep(0.3)
        return await inbox.send("a", "new")

    sent = asyncio.ensure_future(later())
    got = await bounded(inbox.take("a", reader="r", wait=3))
    assert got == [(await sent, "new")]


async def test_a_box_ttl_and_a_message_max_age_are_apart(inbox, engine):
    await inbox.send("a", 1, ttl=100, max_age=0.3)
    await asyncio.sleep(0.5)
    assert await inbox.take("a", reader="r") == []
    assert 90 < await _ttl(engine, inbox, "a") <= 100


async def test_a_message_past_its_max_age_is_removed_without_a_log(inbox, caplog):
    await inbox.send("a", "old", max_age=0.2)
    await asyncio.sleep(0.4)
    with caplog.at_level(logging.ERROR, logger="kubed.mcp.queue"):
        assert await inbox.take("a", reader="r") == []
    assert [r for r in caplog.records if r.name == "kubed.mcp.queue"] == []
    assert await inbox.size("a") == 0


async def test_an_entry_whose_age_is_not_a_number_is_a_bad_entry(inbox, engine, caplog):
    client = await engine.client()
    await client.xadd(inbox._key("a"), {"m": b"1", "a": b"soon"})
    good = await inbox.send("a", "ok")
    with caplog.at_level(logging.ERROR, logger="kubed.mcp.queue"):
        assert await inbox.take("a", reader="r") == [(good, "ok")]
    assert len([r for r in caplog.records if r.name == "kubed.mcp.queue"]) == 1
    assert await inbox.size("a") == 1


async def test_the_largest_max_age_keeps_every_message(inbox):
    first = await inbox.send("a", 1)
    last = await inbox.send("a", 2, max_age=2**53)
    assert await inbox.take("a", reader="r") == [(first, 1), (last, 2)]


@pytest.mark.parametrize(
    "max_age",
    [0, -1, True, False, float("nan"), float("inf"), 10**400, 2**53 + 1, "1", 0.0],
)
async def test_a_bad_max_age_is_a_value_error_before_any_call(max_age):
    with pytest.raises(ValueError, match="max_age"):
        await Inbox(_Never(), prefix="p").send("a", 1, max_age=max_age)


class _Never(MemoryEngine):
    async def client(self):
        raise AssertionError("a client call")

    async def subscriber(self):
        raise AssertionError("a client call")


@pytest.mark.parametrize("box", ["", " a", "a b", "a\nb", "a\x00b"])
async def test_a_box_or_reader_with_whitespace_or_a_control_character_is_refused(box):
    inbox = Inbox(_Never(), prefix="p")
    text = "inbox (box|reader) .* is empty or holds whitespace or a control character"
    with pytest.raises(ValueError, match=text):
        await inbox.send(box, 1)
    with pytest.raises(ValueError, match=text):
        await inbox.take(box, reader="r")
    with pytest.raises(ValueError, match=text):
        await inbox.take("a", reader=box)
    with pytest.raises(ValueError, match=text):
        await inbox.ack(box, ["1-1"])
    with pytest.raises(ValueError, match=text):
        await inbox.delete(box)


async def test_a_value_of_the_wrong_type_is_a_type_error():
    inbox = Inbox(_Never(), prefix="p")
    with pytest.raises(TypeError, match=r"^inbox box must be a str; got 3$"):
        await inbox.send(3, 1)
    with pytest.raises(TypeError, match=r"^inbox box must be a str; got None$"):
        await inbox.delete(None)
    with pytest.raises(TypeError, match=r"^inbox reader must be a str; got 3$"):
        await inbox.take("a", reader=3)
    with pytest.raises(TypeError, match="inbox id must be a str"):
        await inbox.ack("a", [1])
    with pytest.raises(ValueError, match="is not a message id"):
        await inbox.ack("a", ["x"])
    with pytest.raises(TypeError, match="inbox ids must be an iterable of str"):
        await inbox.ack("a", "1-1")


@pytest.mark.parametrize("count", [0, -1, True, 1.5, "2"])
async def test_a_count_that_is_not_an_int_above_zero_is_refused(count):
    inbox = Inbox(_Never(), prefix="p")
    with pytest.raises((TypeError, ValueError), match="inbox count"):
        await inbox.take("a", reader="r", count=count)


@pytest.mark.parametrize("max_len", [0, -1, True, 2.5, "2"])
async def test_a_max_len_that_is_not_an_int_above_zero_is_refused(max_len):
    inbox = Inbox(_Never(), prefix="p")
    with pytest.raises((TypeError, ValueError), match="inbox max_len"):
        await inbox.send("a", 1, max_len=max_len)


async def test_the_checks_make_no_client_call():
    inbox = Inbox(_Never(), prefix="p")
    with pytest.raises(ValueError):
        await inbox.send("", 1)
    with pytest.raises(TypeError):
        await inbox.send("a", None)
    assert await inbox.ack("a", []) == 0  # nothing to remove, no call


async def test_an_entry_without_a_message_is_dropped_and_logged_once_per_box(
    inbox, engine, caplog
):
    client = await engine.client()
    key = inbox._key("a")
    await client.xadd(key, {"x": b"1"})
    await client.xadd(key, {"x": b"2"})
    good = await inbox.send("a", "ok")
    with caplog.at_level(logging.ERROR, logger="kubed.mcp.queue"):
        assert await inbox.take("a", reader="r") == [(good, "ok")]
    records = [r for r in caplog.records if r.name == "kubed.mcp.queue"]
    assert len(records) == 1 and "'a'" in records[0].getMessage()
    assert await client.xlen(key) == 1  # the bad entries are gone
    caplog.clear()
    await client.xadd(key, {"x": b"3"})
    assert await inbox.take("a", reader="r") == []
    assert [r for r in caplog.records if r.name == "kubed.mcp.queue"] == []
    assert await client.xlen(key) == 1


async def test_a_bad_entry_that_is_not_json_is_removed_and_logged_once_per_box(
    inbox, engine, caplog
):
    client = await engine.client()
    key = inbox._key("a")
    await client.xadd(key, {"m": b"{"})
    good = await inbox.send("a", "ok")
    with caplog.at_level(logging.ERROR, logger="kubed.mcp.queue"):
        assert await inbox.take("a", reader="r") == [(good, "ok")]
    records = [r for r in caplog.records if r.name == "kubed.mcp.queue"]
    assert len(records) == 1 and "'a'" in records[0].getMessage()
    assert await client.xlen(key) == 1
    caplog.clear()
    await client.xadd(key, {"m": b"{"})
    assert await inbox.take("a", reader="r") == []
    assert [r for r in caplog.records if r.name == "kubed.mcp.queue"] == []
    assert await client.xlen(key) == 1


async def test_retake_removes_a_bad_entry_and_logs_once_per_box(inbox, engine, caplog):
    client = await engine.client()
    key = inbox._key("a")
    good = await inbox.send("a", "ok")
    await client.xadd(key, {"m": b"{"})
    await client.xadd(key, {"x": b"1"})
    # a reader that took them raw and died: all three are pending
    await client.xgroup_create(key, "readers", id="0")
    await client.xreadgroup("readers", "dead", streams={key: ">"}, count=10)
    with caplog.at_level(logging.ERROR, logger="kubed.mcp.queue"):
        assert await inbox.retake("a", reader="b", idle=0) == [(good, "ok")]
    records = [r for r in caplog.records if r.name == "kubed.mcp.queue"]
    assert len(records) == 1 and "'a'" in records[0].getMessage()
    assert await client.xlen(key) == 1


async def test_a_take_waits_and_wakes_on_a_send(inbox, bounded):
    async def later():
        await asyncio.sleep(0.2)
        return await inbox.send("a", "hi")

    started = time.monotonic()
    sender = asyncio.create_task(later())
    got = await bounded(inbox.take("a", reader="r", wait=2))
    assert time.monotonic() - started < 1.5
    assert got == [(await sender, "hi")]


async def test_a_take_with_nothing_to_give_returns_empty_at_its_deadline(
    inbox, bounded
):
    started = time.monotonic()
    assert await bounded(inbox.take("a", reader="r", wait=0.3)) == []
    assert 0.29 <= time.monotonic() - started < 1.5


@pytest.mark.parametrize("wait", [-1, -0.1, math.nan, math.inf, True])
async def test_a_wait_that_is_not_a_finite_number_of_seconds_is_refused(wait):
    inbox = Inbox(_Never(), prefix="p")
    with pytest.raises(ValueError, match="inbox wait"):
        await inbox.take("a", reader="r", wait=wait)


@pytest.mark.parametrize("idle", [-1, math.nan, math.inf, True])
async def test_an_idle_that_is_not_a_finite_number_of_seconds_is_refused(idle):
    inbox = Inbox(_Never(), prefix="p")
    with pytest.raises(ValueError, match="inbox idle"):
        await inbox.retake("a", reader="r", idle=idle)


class _Spy(MemoryEngine):
    """Wraps an engine and counts the blocking reads made on each of its clients."""

    def __init__(self, engine):
        self._engine = engine
        self.remote = engine.remote
        self.blocking = 0  # on subscriber()
        self.blocking_on_client = 0
        self.reads = 0  # every xreadgroup, blocking or not

    @property
    def where(self):
        return self._engine.where

    async def client(self):
        return _Watched(await self._engine.client(), self, "blocking_on_client")

    async def subscriber(self):
        return _Watched(await self._engine.subscriber(), self, "blocking")


class _Watched:
    def __init__(self, client, spy, counter):
        self._client = client
        self._spy = spy
        self._counter = counter

    def __getattr__(self, name):
        return getattr(self._client, name)

    async def xreadgroup(self, *args, block=None, **kwargs):
        self._spy.reads += 1
        if block is not None:
            setattr(self._spy, self._counter, getattr(self._spy, self._counter) + 1)
        return await self._client.xreadgroup(*args, block=block, **kwargs)


async def test_a_waiting_take_blocks_on_the_subscriber_and_never_on_client(
    engine, bounded
):
    spy = _Spy(engine)
    inbox = Inbox(spy, prefix=f"t{uuid4().hex[:12]}")
    try:
        # a box that is not there is waited for without blocking; an empty one blocks
        await inbox.ack("a", [await inbox.send("a", 0)])
        waiting = [
            asyncio.create_task(inbox.take("a", reader=f"r{n}", wait=1))
            for n in range(3)
        ]
        if engine.remote:  # redis blocks, on the subscriber's connection

            async def blocked():
                while spy.blocking < 3:
                    await asyncio.sleep(0.01)

            await bounded(blocked(), 2.0)
        await bounded(asyncio.gather(*waiting), 3.0)
        assert spy.blocking_on_client == 0
        if (
            not engine.remote
        ):  # memory polls: a cancelled blocking read would claim mail
            assert spy.blocking == 0
        await inbox.take("a", reader="q")  # no wait: no block anywhere
        assert spy.blocking_on_client == 0
    finally:
        await inbox.delete("a")


async def test_a_cancelled_wait_raises_only_cancelled_and_loses_nothing(inbox, bounded):
    waiting = asyncio.create_task(inbox.take("a", reader="x", wait=1))
    await asyncio.sleep(0.2)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await bounded(waiting, 2.0)
    sent = await inbox.send("a", "m")
    assert await bounded(inbox.take("a", reader="y")) == [(sent, "m")]
    assert await bounded(inbox.retake("a", reader="z", idle=0)) == [(sent, "m")]

    async def later():
        await asyncio.sleep(0.2)
        return await inbox.send("a", "n")

    # the connection the cancelled read used still works, and a wait still wakes
    sender = asyncio.create_task(later())
    got = await bounded(inbox.take("a", reader="w", wait=2))
    assert got == [(await sender, "n")]


async def test_a_wait_ends_empty_when_its_box_is_deleted_and_the_box_stays_gone(
    inbox, engine, bounded
):
    await inbox.send("a", 1)
    await inbox.take("a", reader="x")

    async def drop():
        await asyncio.sleep(0.2)
        return await inbox.delete("a")

    dropper = asyncio.create_task(drop())
    started = time.monotonic()
    assert await bounded(inbox.take("a", reader="y", wait=2)) == []
    # redis wakes the wait at the delete; memory notices at its next slice (<= 1 s)
    assert time.monotonic() - started < 1.5
    assert await dropper is True
    client = await engine.client()
    assert await client.exists(inbox._key("a")) == 0


def _racy(engine):
    """An ``Inbox`` that loses its box right after it makes the group."""

    class Racy(Inbox):
        async def _group(self, client, key):
            made = await super()._group(client, key)
            await client.delete(key)
            return made

    return Racy(engine, prefix=f"t{uuid4().hex[:12]}")


@pytest.mark.parametrize("wait", [0, 0.3])
async def test_a_box_deleted_right_after_its_group_is_made_is_empty(engine, wait):
    racy = _racy(engine)
    await racy.send("a", 1)
    assert await racy.take("a", reader="r", wait=wait) == []
    await racy.send("a", 1)
    assert await racy.retake("a", reader="r", idle=0) == []


@pytest.mark.parametrize(
    "bad",
    [
        "x",
        "1",
        "1-",
        "-1",
        "a-b",
        "1-2-3",
        " 1-2",
        "1-2\n",
        "\u0661-\u0662",
        f"{2**64}-0",
        "0-" + str(2**64),
    ],
)
async def test_ack_refuses_an_id_send_could_not_have_returned(inbox, bad):
    sent = await inbox.send("a", 1)
    with pytest.raises(ValueError, match="is not a message id") as raised:
        await inbox.ack("a", [sent, bad])
    assert "inbox:" not in str(raised.value)
    assert await inbox.size("a") == 1  # nothing was removed


async def test_ack_accepts_the_largest_id(inbox):
    assert await inbox.ack("a", [f"{2**64 - 1}-{2**64 - 1}"]) == 0


async def test_a_take_whose_window_held_only_bad_entries_still_gives_the_good_ones(
    inbox, engine
):
    client = await engine.client()
    key = inbox._key("a")
    for _ in range(3):
        await client.xadd(key, {"m": b"{"})
    good = await inbox.send("a", "ok")
    assert await inbox.take("a", reader="r", count=2) == [(good, "ok")]
    for _ in range(3):
        await client.xadd(key, {"x": b"1"})
    good = await inbox.send("a", "again")
    assert await inbox.take("a", reader="r", count=2, wait=0.5) == [(good, "again")]


async def test_an_entry_whose_message_is_json_null_is_a_bad_entry(inbox, engine):
    client = await engine.client()
    key = inbox._key("a")
    await client.xadd(key, {"m": b"null"})
    good = await inbox.send("a", 0)
    assert await inbox.take("a", reader="r") == [(good, 0)]
    assert await client.xlen(key) == 1


async def test_size_counts_what_is_not_acknowledged_and_makes_nothing(inbox, engine):
    client = await engine.client()
    assert await inbox.size("a") == 0
    assert await client.exists(inbox._key("a")) == 0
    ids = [await inbox.send("a", n) for n in range(3)]
    assert await inbox.size("a") == 3
    await inbox.take("a", reader="r", count=2)
    assert await inbox.size("a") == 3
    await inbox.ack("a", ids[:1])
    assert await inbox.size("a") == 2
    await inbox.delete("a")
    assert await inbox.size("a") == 0


async def test_size_checks_its_box_before_any_call():
    with pytest.raises(ValueError, match="inbox box"):
        await Inbox(_Never(), prefix="p").size("a b")


async def test_peek_lists_the_oldest_messages_with_their_ids_and_count_caps_it(inbox):
    ids = [await inbox.send("a", n) for n in range(4)]
    assert await inbox.peek("a", 2) == [(ids[0], 0), (ids[1], 1)]
    assert await inbox.peek("a", count=10) == [(i, n) for n, i in enumerate(ids)]
    assert all(isinstance(i, str) for i, _ in await inbox.peek("a", 3))


async def test_a_peek_takes_nothing(inbox):
    ids = [await inbox.send("a", n) for n in range(3)]
    first = await inbox.peek("a", 3)
    assert await inbox.peek("a", 3) == first
    assert await inbox.size("a") == 3
    assert (
        await inbox.take("a", reader="r")
        == first
        == [(i, n) for n, i in enumerate(ids)]
    )


async def test_a_taken_message_is_still_peeked_and_a_peek_gives_it_to_no_one(inbox):
    sent = await inbox.send("a", "m")
    await inbox.take("a", reader="r")
    assert await inbox.peek("a", 5) == [(sent, "m")]
    assert await inbox.take("a", reader="other") == []
    assert await inbox.retake("a", reader="other", idle=0) == [(sent, "m")]


async def test_a_peek_of_a_missing_box_is_empty_and_makes_nothing(inbox, engine):
    client = await engine.client()
    assert await inbox.peek("nobody", 3) == []
    assert await client.exists(inbox._key("nobody")) == 0
    ids = [await inbox.send("sent", n) for n in range(2)]
    assert len(await inbox.peek("sent", 5)) == 2
    assert await client.xinfo_groups(inbox._key("sent")) == []
    assert [i for i, _ in await inbox.take("sent", reader="r")] == ids


async def test_a_peek_does_not_list_a_deleted_box_or_an_acknowledged_message(inbox):
    ids = [await inbox.send("a", n) for n in range(3)]
    await inbox.ack("a", ids[:1])
    assert [i for i, _ in await inbox.peek("a", 5)] == ids[1:]
    await inbox.delete("a")
    assert await inbox.peek("a", 5) == []


async def test_a_peek_never_waits(engine, bounded):
    spy = _Spy(engine)
    inbox = Inbox(spy, prefix=f"t{uuid4().hex[:12]}")
    assert await bounded(inbox.peek("a", 3), 1) == []
    assert spy.blocking == 0 and spy.blocking_on_client == 0 and spy.reads == 0


async def test_a_peek_skips_an_entry_with_no_message_and_leaves_it(
    inbox, engine, caplog
):
    client = await engine.client()
    key = inbox._key("a")
    first = await inbox.send("a", 1)
    await client.xadd(key, {"x": b"1"})
    await client.xadd(key, {"m": b"null"})
    last = await inbox.send("a", 2)
    with caplog.at_level(logging.DEBUG, logger="kubed.mcp.queue"):
        assert await inbox.peek("a", 2) == [(first, 1), (last, 2)]
    assert caplog.records == []
    assert await client.xlen(key) == 4


async def test_a_peek_of_more_than_the_box_returns_all_of_it_once_in_order(inbox):
    ids = [await inbox.send("a", n) for n in range(7)]
    everything = [(i, n) for n, i in enumerate(ids)]
    assert await inbox.peek("a", 100) == everything
    assert await inbox.peek("a", 3) == everything[:3]


@pytest.mark.parametrize("box", ["", " ", "a b", "a\nb"])
async def test_peek_refuses_a_bad_box_before_any_call(box):
    with pytest.raises(ValueError, match="inbox box"):
        await Inbox(_Never(), prefix="p").peek(box, 1)


async def test_peek_refuses_a_box_that_is_not_a_str_before_any_call():
    with pytest.raises(TypeError, match=r"^inbox box must be a str; got 3$"):
        await Inbox(_Never(), prefix="p").peek(3, 1)


@pytest.mark.parametrize("count", [0, -1, True, 1.5, "2"])
async def test_peek_refuses_a_bad_count_before_any_call(count):
    with pytest.raises((TypeError, ValueError), match="inbox count"):
        await Inbox(_Never(), prefix="p").peek("a", count)


async def test_pending_lists_the_ids_a_reader_holds_oldest_first(inbox):
    ids = [await inbox.send("a", n) for n in range(3)]
    taken = await inbox.take("a", reader="a", count=2)
    got = await inbox.pending("a", "a")
    assert got == [i for i, _ in taken] == ids[:2]
    assert all(isinstance(i, str) for i in got)
    assert await inbox.pending("a", "b") == []


async def test_pending_takes_and_changes_nothing(inbox):
    ids = [await inbox.send("a", n) for n in range(3)]
    await inbox.take("a", reader="a", count=2)
    assert await inbox.pending("a", "a") == await inbox.pending("a", "a")
    assert await inbox.size("a") == 3
    assert [i for i, _ in await inbox.take("a", reader="b")] == ids[2:]


async def test_an_acknowledged_message_is_not_pending(inbox):
    ids = [await inbox.send("a", n) for n in range(3)]
    await inbox.ack("a", ids[:1])
    await inbox.take("a", reader="a", count=2)
    assert await inbox.pending("a", "a") == ids[1:]
    await inbox.ack("a", ids[1:2])
    assert await inbox.pending("a", "a") == ids[2:]
    await inbox.ack("a", ids)
    assert await inbox.pending("a", "a") == []


async def test_pending_of_a_missing_box_or_one_never_taken_from_makes_nothing(
    inbox, engine
):
    client = await engine.client()
    assert await inbox.pending("nobody", "a") == []
    assert await client.exists(inbox._key("nobody")) == 0
    await inbox.send("sent", 1)
    assert await inbox.pending("sent", "a") == []
    assert await client.xinfo_groups(inbox._key("sent")) == []


async def test_a_reader_never_seen_is_empty_and_not_a_consumer(inbox, engine):
    await inbox.send("a", 1)
    await inbox.take("a", reader="a")
    assert await inbox.pending("a", "ghost") == []
    client = await engine.client()
    if hasattr(client, "xinfo_consumers"):
        names = [
            c.get("name", c.get(b"name"))
            for c in await client.xinfo_consumers(inbox._key("a"), "readers")
        ]
        assert "ghost" not in [n.decode() if isinstance(n, bytes) else n for n in names]


async def test_a_retaken_message_is_pending_under_the_reader_that_retook_it(inbox):
    ids = [await inbox.send("a", n) for n in range(2)]
    await inbox.take("a", reader="a", count=2)
    await inbox.retake("a", reader="b", idle=0, count=1)
    assert await inbox.pending("a", "a") == ids[1:]
    assert await inbox.pending("a", "b") == ids[:1]
    await inbox.ack("a", ids[:1])
    assert await inbox.pending("a", "b") == []
    await inbox.ack("a", ids[1:])
    assert await inbox.pending("a", "a") == []


async def test_a_deleted_box_has_nothing_pending(inbox):
    await inbox.send("a", 1)
    await inbox.take("a", reader="a")
    await inbox.delete("a")
    await inbox.send("a", 2)
    assert await inbox.pending("a", "a") == []


async def test_a_message_max_len_pushed_out_is_pending_until_acknowledged(inbox):
    for n in range(3):
        await inbox.send("a", n, max_len=3)
    taken = [i for i, _ in await inbox.take("a", reader="a", count=3)]
    await inbox.send("a", 3, max_len=3)
    listed = await inbox.pending("a", "a")
    assert taken[0] in listed and set(listed) == set(taken)
    await inbox.ack("a", listed)
    assert await inbox.pending("a", "a") == []


async def test_pending_pages_through_more_than_a_page(inbox):
    sent = [await inbox.send("a", n) for n in range(1200)]
    taken = [i for i, _ in await inbox.take("a", reader="a", count=1200)]
    assert taken == sent
    got = await inbox.pending("a", "a")
    assert len(got) == 1200 and len(set(got)) == 1200
    assert got == sent


@pytest.mark.parametrize("name", ["", " a", "a b", "a\nb"])
async def test_pending_refuses_a_bad_box_or_reader_before_any_call(name):
    inbox = Inbox(_Never(), prefix="p")
    text = "inbox (box|reader) .* is empty or holds whitespace or a control character"
    with pytest.raises(ValueError, match=text):
        await inbox.pending(name, "r")
    with pytest.raises(ValueError, match=text):
        await inbox.pending("a", name)


async def test_pending_refuses_a_value_of_the_wrong_type_before_any_call():
    inbox = Inbox(_Never(), prefix="p")
    with pytest.raises(TypeError, match=r"^inbox box must be a str; got 3$"):
        await inbox.pending(3, "r")
    with pytest.raises(TypeError, match=r"^inbox reader must be a str; got 3$"):
        await inbox.pending("a", 3)


async def test_a_wait_on_a_box_never_sent_to_waits_and_makes_nothing(
    inbox, engine, bounded
):
    started = time.monotonic()
    assert await bounded(inbox.take("a", reader="y", wait=0.3)) == []
    assert time.monotonic() - started >= 0.29
    client = await engine.client()
    assert await client.exists(inbox._key("a")) == 0


async def test_a_wait_on_a_box_never_sent_to_gives_the_message_sent_meanwhile(
    inbox, bounded
):
    async def later():
        await asyncio.sleep(0.3)
        return await inbox.send("a", "m")

    sender = asyncio.create_task(later())
    got = await bounded(inbox.take("a", reader="y", wait=3))
    assert got == [(await sender, "m")]


@pytest.mark.parametrize("value", [10**400, -(10**400)])
async def test_a_number_too_big_for_a_float_is_a_value_error(value):
    inbox = Inbox(_Never(), prefix="p")
    with pytest.raises(ValueError, match="inbox wait"):
        await inbox.take("a", reader="r", wait=value)
    with pytest.raises(ValueError, match="inbox idle"):
        await inbox.retake("a", reader="r", idle=value)


async def test_a_huge_finite_idle_is_the_same_as_a_long_one(inbox):
    await inbox.send("a", 1)
    await inbox.take("a", reader="x")
    assert await inbox.retake("a", reader="y", idle=1e30) == []
    assert await inbox.retake("a", reader="y", idle=10**30) == []
    for idle in (1e306, 10**306, 1.7e308):
        assert await inbox.retake("a", reader="y", idle=idle) == []


async def test_retake_gives_what_an_unacknowledged_reader_held_oldest_first(inbox):
    ids = [await inbox.send("a", n) for n in range(2)]
    assert len(await inbox.take("a", reader="a")) == 2
    assert await inbox.retake("a", reader="c", idle=60) == []
    assert await inbox.retake("a", reader="b", idle=0) == [(ids[0], 0), (ids[1], 1)]
    assert await inbox.ack("a", [ids[0]]) == 1
    assert await inbox.retake("a", reader="c", idle=0) == [(ids[1], 1)]


async def test_retake_skips_what_max_len_pushed_out_and_never_raises(inbox):
    first = await inbox.send("a", 1)
    await inbox.take("a", reader="a")
    for n in (2, 3):
        await inbox.send("a", n, max_len=1)
    assert await inbox.retake("a", reader="b", idle=0) == []
    assert first not in [i for i, _ in await inbox.retake("a", reader="b", idle=0)]


async def test_retake_on_a_box_never_sent_to_is_empty_makes_nothing_and_count_caps_it(
    inbox, engine
):
    assert await inbox.retake("nobody", reader="r", idle=0) == []
    assert await (await engine.client()).exists(inbox._key("nobody")) == 0
    ids = [await inbox.send("a", n) for n in range(4)]
    await inbox.take("a", reader="a")
    assert await inbox.retake("a", reader="b", idle=0, count=3) == [
        (ids[0], 0),
        (ids[1], 1),
        (ids[2], 2),
    ]


@pytest.mark.parametrize("idle", [-1, True])
async def test_retake_refuses_a_bad_idle(inbox, idle):
    with pytest.raises(ValueError, match="inbox idle"):
        await inbox.retake("a", reader="r", idle=idle)


async def test_at_least_once_a_dead_readers_mail_comes_back(inbox):
    first = [await inbox.send("a", n) for n in range(3)]
    assert len(await inbox.take("a", reader="a")) == 3  # dies, no ack
    back = await inbox.retake("a", reader="b", idle=0)
    assert [i for i, _ in back] == first
    assert await inbox.ack("a", first) == 3
    more = [await inbox.send("a", n) for n in (3, 4)]
    assert [i for i, _ in await inbox.take("a", reader="b")] == more
    assert await inbox.take("a", reader="b") == []
    assert await inbox.retake("a", reader="c", idle=0) == [
        (i, n) for i, n in zip(more, (3, 4), strict=True)
    ]


async def test_a_redis_that_refuses_connections_is_store_unavailable(engine):
    if not engine.remote:
        pytest.skip("only redis has a connection to lose")
    redis = Redis(RedisSettings(host="127.0.0.1", port=1, password="s3cret"))
    try:
        inbox = Inbox(RedisEngine(redis), prefix="p")
        for call in (
            inbox.send("a", 1),
            inbox.take("a", reader="r"),
            inbox.peek("a", 1),
            inbox.pending("a", "r"),
        ):
            with pytest.raises(
                StoreUnavailable, match=r"^the inbox at .* can't be reached"
            ) as raised:
                await call
            assert "s3cret" not in str(raised.value)
    finally:
        await redis.aclose()


async def test_a_wait_on_a_missing_box_rechecks_once_a_second_on_redis(engine, bounded):
    spy = _Spy(engine)
    inbox = Inbox(spy, prefix=f"t{uuid4().hex[:12]}")

    async def later():
        await asyncio.sleep(2.5)
        return await inbox.send("a", "m")

    try:
        assert await bounded(inbox.take("a", reader="y", wait=2.2), 4.0) == []
        if engine.remote:  # at most one read a second, not one every 50 ms
            assert spy.reads <= 4
        sender = asyncio.create_task(later())
        got = await bounded(inbox.take("a", reader="y", wait=5), 7.0)
        assert got == [(await sender, "m")]
    finally:
        await inbox.delete("a")
