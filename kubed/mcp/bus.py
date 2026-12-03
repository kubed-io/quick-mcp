"""A bus of "this changed" messages on the store's engine.

A ``Bus`` publishes JSON messages on topics and hands them to whoever is listening at
that moment, on burner-redis (``memory``) or Redis pub/sub (``redis``). Nothing is
kept: a message sent while nobody listens is gone, and a listener that starts later
never hears it. ``memory`` reaches only this process; ``redis`` reaches every process
on the same Redis and prefix, and takes one connection per listener (the pool holds
100 by default). It imports no engine at module level: the ``Store`` it holds does,
when the ``Bus`` is built, and needs ``kubed-mcp[store]``.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import math
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from .entrypoints import Implementations
from .store import Engine, Store, StoreUnavailable, _channel, _dump, _guarded

__all__ = ["Bus"]

_log = logging.getLogger("kubed.mcp.bus")

# The most seconds a listen waits for the server to confirm its subscription.
_SUBSCRIBE_TIMEOUT = 5.0
# The longest slice a read waits on the server before it checks its deadline.
_POLL = 1.0


def _topic(topic: Any) -> str:
    if not isinstance(topic, str):
        raise TypeError(f"bus topic must be a str; got {topic!r}")
    if not topic or any(c.isspace() or unicodedata.category(c) == "Cc" for c in topic):
        raise ValueError(
            f"bus topic {topic!r} is empty or holds whitespace or a control character"
        )
    return topic


def _seconds(timeout: Any) -> float:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not math.isfinite(timeout)
        or timeout < 0
    ):
        raise ValueError(f"timeout must be a number of seconds >= 0; got {timeout!r}")
    return float(timeout)


class Bus:
    """Publish, listen and wait on topics, under ``prefix``, on ``engine``.

    Enter it with ``async with``: on a remote engine that pings the server. Every client
    it uses, the ping's included, is the engine's ``subscriber()``, apart from any
    ``Store``'s (on ``memory`` the one burner-redis every store of the loop shares), so
    a subscription never takes a connection from a store's pool. A message is a JSON
    value that is not None. A message sent while nobody listens is gone; ``memory``
    reaches this process only; ``redis`` takes a connection per listener. Each open
    ``listen`` or ``wait_for`` holds one connection for its wait, and the pool is 100
    per process (redis-py's default).
    Leaving the Bus ends every listener still open.
    """

    def __init__(self, engine: Engine, *, prefix: str) -> None:
        if not isinstance(engine, Engine):
            raise TypeError(f"Bus takes an Engine, got {type(engine).__name__}")
        self._store = Store(engine, prefix=prefix)
        self._reported: set[str] = set()
        self._listeners: set[_Listener] = set()
        self._closed = False

    async def __aenter__(self) -> Bus:
        engine = self._store._engine
        if engine.remote:
            async with _guarded(engine, "store"):
                await (await self._subscriber()).ping()
        self._closed = False
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Ends every listener still open; the engine owns the clients, so nothing
        else is closed."""
        self._closed = True  # a listen begun from here on opens nothing
        while self._listeners:
            await self._listeners.pop()._close()

    async def _subscriber(self) -> Any:
        """The engine's subscriber client for the running loop."""
        return await self._store._engine.subscriber()

    def _channel(self, topic: str) -> str:
        return _channel(self._store._prefix, topic)

    async def publish(self, topic: str, message: Any) -> int:
        """Send ``message`` to the listeners on ``topic`` now; how many there were. With
        none, it is gone. A message that JSON doesn't read back equal, or None, is a
        ``TypeError``."""
        channel = self._channel(_topic(topic))
        data = _dump(topic, message, "message")
        async with _guarded(self._store._engine, "store"):
            return int(await (await self._subscriber()).publish(channel, data))

    @asynccontextmanager
    async def listen(self, topic: str) -> AsyncIterator[_Listener]:
        """Listen on ``topic`` for the block: an async iterator of the messages
        published from the moment the block is entered, which is once the server holds
        the subscription. Leaving the block, by exception or cancel too, ends it."""
        channel = self._channel(_topic(topic))
        if self._closed:
            ended = _Listener(None, topic, self)
            ended._closed = True
            yield ended
            return
        pubsub = (await self._subscriber()).pubsub()
        listener = _Listener(pubsub, topic, self)
        self._listeners.add(listener)
        try:
            async with _guarded(self._store._engine, "store"):
                await pubsub.subscribe(channel)
                loop = asyncio.get_running_loop()
                deadline = loop.time() + _SUBSCRIBE_TIMEOUT
                while True:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise TimeoutError
                    reply = await pubsub.get_message(
                        ignore_subscribe_messages=False,
                        timeout=min(remaining, _POLL),
                    )
                    if reply is not None and reply.get("type") == "subscribe":
                        break
        except TimeoutError:
            await listener._close()
            raise StoreUnavailable(
                f"the store at {self._store._engine.where} can't be reached: "
                "TimeoutError"
            ) from None
        except BaseException:
            await listener._close()
            raise
        try:
            yield listener
        finally:
            await listener._close()

    async def wait(self, topic: str, *, timeout: float) -> Any | None:
        """The next message on ``topic``, or None after ``timeout`` seconds. A message
        sent before the call is gone."""
        _topic(topic)
        seconds = _seconds(timeout)
        async with self.listen(topic) as listener:
            return await listener._next(seconds)

    async def wait_for(
        self,
        topic: str,
        check: Callable[[], Any | Awaitable[Any]],
        *,
        timeout: float,
    ) -> Any | None:
        """The first value ``check`` returns that is not None, or None after ``timeout``
        seconds. It listens first, then calls ``check`` (a function or a coroutine
        function), then waits for one message and calls it again, so a change announced
        after ``check`` read its state is found. There is no final ``check`` at the
        deadline, and ``timeout=0`` calls it once. ``check``'s exceptions propagate.
        ``timeout`` does not bound a ``check`` that never returns. It holds one
        connection on ``redis`` while it waits."""
        _topic(topic)
        seconds = _seconds(timeout)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        if self._closed:
            return None
        async with self.listen(topic) as listener:
            while True:
                value = check()
                if inspect.isawaitable(value):
                    value = await value
                if value is not None:
                    return value
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return None
                if await listener._next(remaining) is None and (
                    listener._closed or loop.time() >= deadline
                ):
                    return None


class _Listener:
    """The messages of one ``Bus.listen`` block, as an async iterator."""

    def __init__(self, pubsub: Any, topic: str, bus: Bus) -> None:
        self._pubsub = pubsub
        self._topic = topic
        self._bus = bus
        self._closed = False

    def __aiter__(self) -> _Listener:
        return self

    async def __anext__(self) -> Any:
        message = await self._next(None)
        if message is None:  # only a closed listener ends an unbounded read
            raise StopAsyncIteration
        return message

    async def _next(self, timeout: float | None) -> Any | None:
        """The next JSON message, or None at ``timeout`` seconds (None: no limit, so
        None only once the listener is closed)."""
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while not self._closed:
            wait = _POLL
            if deadline is not None:
                wait = min(max(deadline - loop.time(), 0.0), _POLL)
            try:
                async with _guarded(self._bus._store._engine, "store"):
                    reply = await self._pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=wait
                    )
            except Exception:
                if self._closed:  # closed under this read, with the Bus
                    return None
                raise
            if reply is not None and reply.get("type") == "message":
                try:
                    return json.loads(reply["data"])
                except ValueError:
                    if self._topic not in self._bus._reported:
                        self._bus._reported.add(self._topic)
                        _log.error(
                            "the bus's message on %r is not JSON and is skipped",
                            self._topic,
                        )
            if deadline is not None and loop.time() >= deadline:
                return None
        return None

    async def _close(self) -> None:
        self._closed = True
        self._bus._listeners.discard(self)
        await asyncio.shield(self._shutdown())

    async def _shutdown(self) -> None:
        with contextlib.suppress(Exception):
            await self._pubsub.aclose()


async def _make_bus(
    engines: Implementations[Engine], *, engine: str, prefix: str
) -> Bus:
    """The server's ``Bus``: its engine built by the container (ENT-1, ENT-10)."""
    return Bus(await engines.load(engine), prefix=prefix)
