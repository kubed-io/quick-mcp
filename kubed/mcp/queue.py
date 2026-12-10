"""Boxes of messages held for one named reader until it acknowledges them.

An ``Inbox`` sends JSON messages to named boxes and gives each to one reader, on
burner-redis (``memory``) or Redis (``redis``). A box is a stream with one consumer
group. ``peek`` lists a box without taking from it, and ``pending`` lists what a
reader holds. A message stays until it is acknowledged, deleted, pushed out by
``max_len``, or past the ``max_age`` it was sent with.
It imports no engine at module level: the engine's ``check()`` runs when an ``Inbox`` is
built, and needs ``kubed-mcp[store]``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import unicodedata
from collections.abc import Iterable
from typing import Any

from .entrypoints import Implementations
from .store import Engine, _check_engine, _dump, _ex, _guarded

__all__ = ["Inbox"]

_log = logging.getLogger("kubed.mcp.queue")

_GROUP = "readers"
_PAGE = 1000  # the pending entries one call lists
_SUFFIX = "inbox"
_ID = re.compile(r"(\d+)-(\d+)", re.ASCII)
_MAX_ID = 2**64 - 1
_MAX_MS = 2**53  # an idle this long is as good as any longer one
_MAX_AGE = 2**53  # seconds, the most a max_age is, as a ttl
_MEMORY_POLL = 0.05  # between the reads of a wait on an engine that is not redis-py
_POLL = 1.0  # the longest one blocking read, as the bus's


class _Gone(Exception):
    """The box this call had read from was deleted under it."""


def _name(noun: str, value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError(f"inbox {noun} must be a str; got {value!r}")
    if not value or any(
        c.isspace() or unicodedata.category(c) == "Cc" for c in value
    ):
        raise ValueError(
            f"inbox {noun} {value!r} is empty or holds whitespace or a control "
            "character"
        )
    return value


def _count(noun: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"inbox {noun} must be an int; got {value!r}")
    if value < 1:
        raise ValueError(f"inbox {noun} must be >= 1; got {value!r}")
    return value


def _seconds(noun: str, value: Any) -> float:
    try:
        ok = (
            not isinstance(value, bool)
            and isinstance(value, int | float)
            and math.isfinite(value)
            and value >= 0
        )
    except OverflowError:  # an int too large for a float
        ok = False
    if not ok:
        raise ValueError(
            f"inbox {noun} must be a number of seconds >= 0; got {value!r}"
        )
    return float(value)


def _age(value: Any) -> int | None:
    """The whole milliseconds of ``max_age``, at least 1, or None for no age limit."""
    if value is None:
        return None
    try:
        ok = (
            not isinstance(value, bool)
            and isinstance(value, int | float)
            and math.isfinite(value)
            and 0 < value <= _MAX_AGE
        )
    except OverflowError:  # an int too large for a float
        ok = False
    if not ok:
        raise ValueError(
            f"inbox max_age must be a number of seconds > 0, or None; got {value!r}"
        )
    return max(1, math.ceil(value * 1000))


def _now() -> int:
    """This process's clock in milliseconds, as a message id counts them."""
    return time.time_ns() // 1_000_000


def _id(value: Any) -> str:
    """A message id as ``send`` returns it, checked before the server sees it."""
    if not isinstance(value, str):
        raise TypeError(f"inbox id must be a str; got {value!r}")
    found = _ID.fullmatch(value)
    if not found or any(int(part) > _MAX_ID for part in found.groups()):
        raise ValueError(
            f"inbox id {value!r} is not a message id, as 'send' returns it"
        )
    return value


def _text(value: Any) -> str:
    return value.decode("ascii") if isinstance(value, bytes) else str(value)


def _after(ident: str) -> str:
    """The smallest id above ``ident``: burner-redis has no exclusive ``(`` bound."""
    ms, seq = (int(part) for part in ident.split("-"))
    return f"{ms + 1}-0" if seq == _MAX_ID else f"{ms}-{seq + 1}"


def _is(error: Exception, word: str) -> bool:
    """A server error that starts with ``word``, as ``NOGROUP`` or ``BUSYGROUP``. Both
    engines raise redis-py's ``ResponseError``; the text is what tells them apart."""
    return str(error).split(" ", 1)[0] == word


class Inbox:
    """Send, take, peek, list pending, acknowledge and delete messages in boxes, under
    ``prefix``, on ``engine``.

    A message is a JSON value that is not None. ``take`` gives each message to one
    reader, oldest first; ``ack`` removes it for good. Every method asks the engine for
    the running loop's client, so an ``Inbox`` holds no client and has no ``async
    with``.
    """

    def __init__(self, engine: Engine, *, prefix: str) -> None:
        if not isinstance(engine, Engine):
            raise TypeError(f"Inbox takes an Engine, got {type(engine).__name__}")
        _check_engine(engine)
        self._engine = engine
        self._prefix = prefix
        self._reported: set[str] = set()

    def _key(self, box: str) -> str:
        return f"{self._prefix}:{_SUFFIX}:{box}"

    async def send(
        self,
        box: str,
        message: Any,
        *,
        max_len: int = 10_000,
        ttl: float | None = None,
        max_age: float | None = None,
    ) -> str:
        """Put ``message`` in ``box``; its id. Past ``max_len`` messages the oldest go,
        given out or not. With a ``ttl`` the box expires that many seconds (rounded up)
        after this send; without one the box keeps the expiry it has. With a
        ``max_age`` the message is never given once it is that many seconds old, and
        every message older than that goes first, given out or not. A message that
        JSON doesn't read back equal, or None, is a ``TypeError``."""
        key = self._key(_name("box", box))
        limit = _count("max_len", max_len)
        seconds = _ex(ttl)
        age = _age(max_age)
        data = _dump(box, message, "message")
        fields = {"m": data} if age is None else {"m": data, "a": str(age)}
        async with _guarded(self._engine, "inbox"):
            client = await self._engine.client()
            async with client.pipeline() as pipe:
                if age is not None and (oldest := _now() - age) > 0:
                    # before the add, so the message sent is never among them
                    pipe.xtrim(key, minid=f"{oldest}-0", approximate=False)
                pipe.xadd(key, fields)
                pipe.xtrim(key, maxlen=limit, approximate=False)
                if seconds is not None:
                    pipe.expire(key, seconds)
                replies = await pipe.execute()
        return _text(replies[-3 if seconds is not None else -2])

    async def take(
        self, box: str, *, reader: str, count: int = 10, wait: float = 0
    ) -> list[tuple[str, Any]]:
        """Up to ``count`` messages of ``box`` not yet given to any reader, oldest
        first, now given to ``reader``. ``[]`` when there are none. One past its
        ``max_age`` is removed, not given."""
        key = self._key(_name("box", box))
        who = _name("reader", reader)
        limit = _count("count", count)
        seconds = _seconds("wait", wait)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        async with _guarded(self._engine, "inbox"):
            if seconds == 0:
                client = await self._engine.client()
                try:
                    return await self._give(client, box, key, who, limit, None) or []
                except _Gone:
                    return []
            # a blocking read holds its connection, so it gets the subscriber's
            client = await self._engine.subscriber()
            # burner-redis keeps a cancelled blocking read's waiter, which then claims
            # the next message; so an engine that is not redis-py polls, not blocks
            remote = self._engine.remote
            seen = False  # this call has read the box
            while True:
                slice_ = min(max(deadline - loop.time(), 0.0), _POLL)
                try:
                    # a box that is not there is waited for, not made: until this
                    # call has read it, its reads do not block
                    messages = await self._give(
                        client,
                        box,
                        key,
                        who,
                        limit,
                        None
                        if not seen or not remote
                        else max(1, math.ceil(slice_ * 1000)),
                    )
                except _Gone:
                    return []
                except Exception as error:
                    if seen and (_is(error, "NOGROUP") or _is(error, "UNBLOCKED")):
                        return []  # the box is gone, and stays gone
                    raise
                if messages is None:
                    if seen:
                        return []  # it was there, and is gone
                elif messages:
                    return messages
                else:
                    seen = True
                if loop.time() >= deadline:
                    return []
                if messages is None or not remote:
                    # a missing box is looked at once a slice on redis, as often as
                    # the memory engine polls on its own
                    every = _POLL if remote and messages is None else _MEMORY_POLL
                    await asyncio.sleep(min(every, max(deadline - loop.time(), 0.0)))

    async def _give(
        self,
        client: Any,
        box: str,
        key: str,
        reader: str,
        count: int,
        block: int | None,
    ) -> list[tuple[str, Any]] | None:
        """One read, decoded; None when the box is not there. The entries that hold no
        message are removed, and it reads again while that is all it found (each read
        removes some, so it ends)."""
        while True:
            entries = await self._read(client, key, reader, count, block)
            if entries is None:
                return None
            messages, bad = self._decode(box, entries)
            if not bad:
                return messages
            await self._remove(await self._engine.client(), key, bad)
            if messages:
                return messages
            block = None  # what is left is read now, not waited for

    async def retake(
        self, box: str, *, reader: str, idle: float, count: int = 10
    ) -> list[tuple[str, Any]]:
        """Up to ``count`` messages of ``box`` given to a reader and not acknowledged
        for ``idle`` seconds, oldest first, now given to ``reader``. A message that
        ``max_len`` pushed out meanwhile is not among them, and one past its
        ``max_age`` is removed, not given."""
        key = self._key(_name("box", box))
        who = _name("reader", reader)
        limit = _count("count", count)
        seconds = _seconds("idle", idle)
        millis = _MAX_MS if seconds >= _MAX_MS / 1000 else math.ceil(seconds * 1000)
        messages: list[tuple[str, Any]] = []
        async with _guarded(self._engine, "inbox"):
            client = await self._engine.client()
            cursor = "0-0"
            created = False
            while len(messages) < limit:
                try:
                    reply = await client.xautoclaim(
                        key,
                        _GROUP,
                        who,
                        millis,
                        start_id=cursor,
                        count=limit - len(messages),
                    )
                except Exception as error:
                    if not _is(error, "NOGROUP"):
                        raise
                    if created:  # made a moment ago: the box was deleted since
                        return []
                    created = True
                    if not await self._group(client, key):
                        return []  # a box never sent to is empty; nothing is made
                    continue
                cursor = _text(reply[0])
                found, bad = self._decode(box, [(i, f) for i, f in reply[1] if f])
                messages += found
                if bad:
                    await self._remove(client, key, bad)
                if cursor == "0-0":
                    break
        return messages[:limit]

    async def _group(self, client: Any, key: str) -> bool:
        """Make the group on a box that exists; False when there is no box, which a
        take or retake never makes. A group that is already there is fine."""
        if not await client.exists(key):
            return False
        try:
            await client.xgroup_create(key, _GROUP, id="0")
        except Exception as error:
            if _is(error, "BUSYGROUP"):
                return True
            if await client.exists(key):
                raise
            return False  # deleted since the check
        return True

    async def _read(
        self,
        client: Any,
        key: str,
        reader: str,
        count: int,
        block: int | None,
    ) -> Any:
        """One read, blocking ``block`` ms when given; None when the box is not there.
        The group is made the first time it is missing."""
        for attempt in (0, 1):
            try:
                reply = await client.xreadgroup(
                    _GROUP, reader, streams={key: ">"}, count=count, block=block
                )
            except Exception as error:
                if not _is(error, "NOGROUP"):
                    raise
                if attempt:  # made a moment ago: the box was deleted since
                    raise _Gone from error
                if not await self._group(await self._engine.client(), key):
                    return None
                continue
            return reply[0][1] if reply else []
        return []  # pragma: no cover

    def _decode(
        self, box: str, entries: Any, *, remove: bool = True
    ) -> tuple[list[tuple[str, Any]], list[str]]:
        """The ``(id, message)`` pairs of ``entries``, and the ids of those that hold
        no message, another writer's, or a message past its ``max_age``: removed by
        the caller. The first that holds no message in a box is logged. With
        ``remove`` False nothing is removed, so nothing is logged."""
        messages: list[tuple[str, Any]] = []
        bad: list[str] = []
        now = _now()
        for entry_id, fields in entries:
            ident = _text(entry_id)
            fields = fields or {}
            data = fields.get(b"m", fields.get("m"))
            age = fields.get(b"a", fields.get("a"))
            try:
                value = None if data is None else json.loads(data)
                if value is None:
                    raise ValueError
                if age is not None:
                    limit = _text(age)
                    if not limit.isascii() or not limit.isdigit():
                        raise ValueError
                    if now - int(ident.split("-", 1)[0]) > int(limit):
                        bad.append(ident)  # past its age: gone, not wrong
                        continue
                messages.append((ident, value))
            except ValueError:
                bad.append(ident)
                if remove and box not in self._reported:
                    self._reported.add(box)
                    _log.error(
                        "the inbox %r holds an entry that is not a message and "
                        "removes it",
                        box,
                    )
        return messages, bad

    async def _remove(self, client: Any, key: str, ids: list[str]) -> int:
        async with client.pipeline() as pipe:
            pipe.xack(key, _GROUP, *ids)
            pipe.xdel(key, *ids)
            _, deleted = await pipe.execute()
        return int(deleted)

    async def ack(self, box: str, ids: Iterable[str]) -> int:
        """Remove the messages ``ids`` from ``box`` for good, given out or not; how
        many it removed. An id that is gone counts 0."""
        key = self._key(_name("box", box))
        if isinstance(ids, str | bytes):
            raise TypeError(f"inbox ids must be an iterable of str; got {ids!r}")
        wanted = [_id(one) for one in ids]
        if not wanted:
            return 0
        async with _guarded(self._engine, "inbox"):
            return await self._remove(await self._engine.client(), key, wanted)

    async def size(self, box: str) -> int:
        """How many messages ``box`` holds that are not acknowledged, taken or not;
        0 for a box that doesn't exist. It makes nothing."""
        key = self._key(_name("box", box))
        async with _guarded(self._engine, "inbox"):
            return int(await (await self._engine.client()).xlen(key))

    async def peek(self, box: str, count: int) -> list[tuple[str, Any]]:
        """Up to ``count`` messages of ``box``, oldest first, taken or not, without
        taking them, and makes nothing. An entry that holds no message is skipped and
        left in place; ``[]`` for a box that doesn't exist."""
        key = self._key(_name("box", box))
        limit = _count("count", count)
        messages: list[tuple[str, Any]] = []
        async with _guarded(self._engine, "inbox"):
            client = await self._engine.client()
            start = "-"
            while len(messages) < limit:
                entries = await client.xrange(
                    key, start, "+", count=limit - len(messages)
                )
                if not entries:
                    break
                found, _ = self._decode(box, entries, remove=False)
                messages += found
                start = _after(_text(entries[-1][0]))
        return messages

    async def pending(self, box: str, reader: str) -> list[str]:
        """The ids ``reader`` holds from ``box``, taken and not yet acknowledged,
        oldest first. It makes nothing: ``[]`` for a box, group or reader that doesn't
        exist. A message ``max_len`` pushed out stays listed until acknowledged."""
        key = self._key(_name("box", box))
        who = _name("reader", reader)
        ids: list[str] = []
        async with _guarded(self._engine, "inbox"):
            client = await self._engine.client()
            start = "-"
            while True:
                try:
                    rows = await client.xpending_range(
                        key, _GROUP, start, "+", _PAGE, consumername=who
                    )
                except Exception as error:
                    if _is(error, "NOGROUP"):
                        return []
                    raise
                ids += [
                    _text(row.get(b"message_id", row.get("message_id"))) for row in rows
                ]
                if len(rows) < _PAGE:
                    return ids
                start = _after(ids[-1])

    async def delete(self, box: str) -> bool:
        """Remove ``box`` and its messages; True when it existed."""
        key = self._key(_name("box", box))
        async with _guarded(self._engine, "inbox"):
            return int(await (await self._engine.client()).delete(key)) == 1


async def _make_inbox(
    engines: Implementations[Engine], *, engine: str, prefix: str
) -> Inbox:
    """The server's ``Inbox``: its engine built by the container (ENT-1, ENT-10)."""
    return Inbox(await engines.load(engine), prefix=prefix)
