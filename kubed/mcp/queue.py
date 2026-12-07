"""Boxes of messages held for one named reader until it acknowledges them.

An ``Inbox`` sends JSON messages to named boxes and gives each to one reader, on
burner-redis (``memory``) or Redis (``redis``). A box is a stream with one consumer
group. A message stays until it is acknowledged, deleted, or pushed out by ``max_len``.
It imports no engine at module level: the engine's ``check()`` runs when an ``Inbox`` is
built, and needs ``kubed-mcp[store]``.
"""

from __future__ import annotations

import json
import logging
import unicodedata
from collections.abc import Iterable
from typing import Any

from .entrypoints import Implementations
from .store import Engine, _check_engine, _dump, _guarded

__all__ = ["Inbox"]

_log = logging.getLogger("kubed.mcp.queue")

_GROUP = "readers"
_SUFFIX = "inbox"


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


def _text(value: Any) -> str:
    return value.decode("ascii") if isinstance(value, bytes) else str(value)


def _is(error: Exception, word: str) -> bool:
    """A server error that starts with ``word``, as ``NOGROUP`` or ``BUSYGROUP``. Both
    engines raise redis-py's ``ResponseError``; the text is what tells them apart."""
    return str(error).split(" ", 1)[0] == word


class Inbox:
    """Send, take, acknowledge and delete messages in boxes, under ``prefix``, on
    ``engine``.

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

    async def send(self, box: str, message: Any, *, max_len: int = 10_000) -> str:
        """Put ``message`` in ``box``; its id. Past ``max_len`` messages the oldest go,
        given out or not. A message that JSON doesn't read back equal, or None, is a
        ``TypeError``."""
        key = self._key(_name("box", box))
        limit = _count("max_len", max_len)
        data = _dump(box, message, "message")
        async with _guarded(self._engine, "inbox"):
            client = await self._engine.client()
            async with client.pipeline() as pipe:
                pipe.xadd(key, {"m": data})
                pipe.xtrim(key, maxlen=limit, approximate=False)
                added, _ = await pipe.execute()
        return _text(added)

    async def take(
        self, box: str, *, reader: str, count: int = 10, wait: float = 0
    ) -> list[tuple[str, Any]]:
        """Up to ``count`` messages of ``box`` not yet given to any reader, oldest
        first, now given to ``reader``. ``[]`` when there are none."""
        key = self._key(_name("box", box))
        who = _name("reader", reader)
        limit = _count("count", count)
        if wait != 0:
            raise NotImplementedError("Task 2")
        async with _guarded(self._engine, "inbox"):
            client = await self._engine.client()
            entries = await self._read(client, key, who, limit)
            messages, bad = self._decode(box, entries)
            if bad:
                await self._remove(client, key, bad)
        return messages

    async def _read(self, client: Any, key: str, reader: str, count: int) -> Any:
        """One non-blocking read; the group is made the first time it is missing."""
        for attempt in (0, 1):
            try:
                reply = await client.xreadgroup(
                    _GROUP, reader, streams={key: ">"}, count=count
                )
            except Exception as error:
                if attempt or not _is(error, "NOGROUP"):
                    raise
                try:
                    await client.xgroup_create(key, _GROUP, id="0", mkstream=True)
                except Exception as created:
                    if not _is(created, "BUSYGROUP"):
                        raise
                continue
            return reply[0][1] if reply else []
        return []  # pragma: no cover

    def _decode(
        self, box: str, entries: Any
    ) -> tuple[list[tuple[str, Any]], list[str]]:
        """The ``(id, message)`` pairs of ``entries``, and the ids of those that hold
        no message: another writer's, removed by the caller. The first in a box is
        logged."""
        messages: list[tuple[str, Any]] = []
        bad: list[str] = []
        for entry_id, fields in entries:
            ident = _text(entry_id)
            data = (fields or {}).get(b"m", (fields or {}).get("m"))
            try:
                if data is None:
                    raise ValueError
                messages.append((ident, json.loads(data)))
            except ValueError:
                bad.append(ident)
                if box not in self._reported:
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
        wanted = list(ids)
        for one in wanted:
            if not isinstance(one, str):
                raise TypeError(f"inbox id must be a str; got {one!r}")
        if not wanted:
            return 0
        async with _guarded(self._engine, "inbox"):
            return await self._remove(await self._engine.client(), key, wanted)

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
