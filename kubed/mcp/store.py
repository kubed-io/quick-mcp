"""A store of JSON values, on ``memory://`` or ``redis://``.

A ``Store`` keeps one JSON value per key, every key under the store's prefix, on
burner-redis (``memory://``) or a Redis server (``redis://``, ``rediss://``). It
imports no engine at module level: the engine's module is imported when a ``Store`` is
built, and needs ``kubed-mcp[store]``.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import math
import re
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from typing import Any

from ._builtins import StoreSettings, _scheme
from .entrypoints import Group, Implementations

__all__ = [
    "STORES",
    "Engine",
    "MemoryEngine",
    "RedisEngine",
    "Store",
    "StoreConflict",
    "StoreSettings",
    "StoreUnavailable",
]

_log = logging.getLogger("kubed.mcp.store")

# One memory engine per URL and event loop: burner-redis is loop-affine, so an engine
# is never handed to a loop it was not made on.
_engines: dict[tuple[str, int], tuple[asyncio.AbstractEventLoop, Any]] = {}

_TRIES = 10

# KEYS[1]  <prefix>:<key>
# ARGV[1]  '0': expect no key; '1': expect the key to hold exactly ARGV[2]
# ARGV[2]  the bytes read, as read ('' with '0')
# ARGV[3]  'set' or 'del'
# ARGV[4]  the bytes to write ('' with 'del')
# ARGV[5]  whole seconds to EX, or '' for no expiry
# returns  1 when written or deleted; 0 when the key no longer matches, nothing changed
_CAS = """
local cur = redis.call('GET', KEYS[1])
if ARGV[1] == '0' then
  if cur then return 0 end
elseif cur ~= ARGV[2] then
  return 0
end
if ARGV[3] == 'del' then
  redis.call('DEL', KEYS[1])
elseif ARGV[5] == '' then
  redis.call('SET', KEYS[1], ARGV[4])
else
  redis.call('SET', KEYS[1], ARGV[4], 'EX', ARGV[5])
end
return 1
"""

# KEYS[1]  <prefix>:<key>
# returns  0 when the key is missing; else 1, its bytes written again with no expiry
_PERSIST = """
local cur = redis.call('GET', KEYS[1])
if not cur then return 0 end
redis.call('SET', KEYS[1], cur)
return 1
"""

# The most whole seconds an EX takes. Redis reads EX as signed 64-bit milliseconds and
# adds the clock, so its limit is a little under 2**63 // 1000 (about 9.2e15); 2**53
# (about 9.0e15, some 285 million years) stays clear of it.
_MAX_EX = 2**53


class _Sentinel:
    def __init__(self, name: str) -> None:
        self._name = name

    def __repr__(self) -> str:
        return self._name


class StoreUnavailable(RuntimeError):
    """The store's server can't be reached."""


class StoreConflict(RuntimeError):
    """An update lost to another writer on every try."""


def _masked(url: str) -> str:
    """``url`` with its credentials hidden, for a message: the whole userinfo, and a
    query value named ``username`` or ending in ``password``, become ``***``."""
    scheme, sep, rest = url.partition("://")
    if not sep or scheme == "memory":
        return url
    if "@" in rest:
        # Up to the last "@" is userinfo, whatever it holds: a password may carry an
        # unescaped "/", "?" or "#".
        authority, tail = "***@", rest.rpartition("@")[2]
        end = next((i for i, c in enumerate(tail) if c in "/?#"), len(tail))
        authority, tail = authority + tail[:end], tail[end:]
    else:
        end = next((i for i, c in enumerate(rest) if c in "/?#"), len(rest))
        authority, tail = rest[:end], rest[end:]
    path, mark, query = tail.partition("?")
    query = re.sub(r"(?i)((?:^|&)(?:[^&=]*password|username)=)[^&#]*", r"\1***", query)
    return f"{scheme}://{authority}{path}{mark}{query}"


class Engine:
    """What a store engine is: the client a ``Store`` and ``Bus`` talk to.

    A distribution registers a subclass in the entry-point group
    ``stores.mcp.kubed.io``, named by each of its ``schemes``.
    """

    schemes: tuple[str, ...] = ()
    # True when each ``Store`` owns its client and closes it on exit; the store then
    # guards that client's errors as redis-py's, so it must be a redis-py client.
    closes: bool = False

    @classmethod
    def check(cls) -> None:
        """Import what the engine needs, or raise ``ImportError``."""

    @classmethod
    async def open(cls, url: str) -> Any:
        """The client for ``url``."""
        raise NotImplementedError


class MemoryEngine(Engine):
    """The shared burner-redis of this event loop, one per URL."""

    schemes = ("memory",)

    @classmethod
    def check(cls) -> None:
        import burner_redis  # noqa: F401

    @classmethod
    async def open(cls, url: str) -> Any:
        import burner_redis

        for key, (loop, client) in list(_engines.items()):
            if loop.is_closed():
                del _engines[key]
                with contextlib.suppress(Exception):
                    await client.aclose()
        running = asyncio.get_running_loop()
        entry = _engines.get((url, id(running)))
        if entry is None or entry[0] is not running:
            entry = _engines[(url, id(running))] = (running, burner_redis.BurnerRedis())
        return entry[1]


class RedisEngine(Engine):
    """A new ``redis.asyncio`` client, which the caller closes."""

    schemes = ("redis", "rediss")
    closes = True

    @classmethod
    def check(cls) -> None:
        import redis.asyncio  # noqa: F401

    @classmethod
    async def open(cls, url: str) -> Any:
        import redis.asyncio

        try:
            return redis.asyncio.Redis.from_url(url)
        except ValueError:  # redis-py's text can quote part of the password
            raise ValueError(f"the store URL {_masked(url)} can't be read") from None


def _dist_of(engine: type) -> str:
    """The distribution that registers ``engine`` in ``STORES``, for a message."""
    from importlib import metadata

    for point in metadata.entry_points(group=STORES.name):
        if point.value.partition(":")[0] == engine.__module__ and point.dist:
            return point.dist.name
    return "an added engine"


STORES = Group(
    "stores.mcp.kubed.io",
    base=Engine,
    scheme_attr="schemes",
    required=True,
    distribution="kubed-mcp",
)


async def _make_store(
    engines: Implementations[Engine], *, url: str, prefix: str
) -> Store:
    """The server's ``Store``: its engine built by the container (ENT-1, ENT-10)."""
    _scheme(url)
    return Store(url, prefix=prefix, engine=await engines.load_url(url))


def _ex(ttl: float | None) -> int | None:
    """The whole seconds to ``EX`` for ``ttl``, at least 1, or None for no expiry."""
    if ttl is None:
        return None
    if (
        isinstance(ttl, bool)
        or not isinstance(ttl, int | float)
        or not math.isfinite(ttl)
        or ttl <= 0
    ):
        raise ValueError(f"ttl must be a number of seconds > 0, or None; got {ttl!r}")
    seconds = max(1, math.ceil(ttl))
    if seconds > _MAX_EX:
        raise ValueError(f"ttl must be a number of seconds > 0, or None; got {ttl!r}")
    return seconds


def _glob(text: str) -> str:
    """``text`` as a ``SCAN`` pattern that matches it literally."""
    return re.sub(r"([\\*?\[\]])", r"\\\1", text)


def _channel(prefix: str, topic: str) -> str:
    """The pub/sub channel of ``topic`` under ``prefix``."""
    return f"{prefix}:bus:{topic}"


def _key(key: Any) -> str:
    if not isinstance(key, str):
        raise TypeError(f"store key must be a str; got {key!r}")
    if not key or any(c.isspace() or unicodedata.category(c) == "Cc" for c in key):
        raise ValueError(
            f"store key {key!r} is empty or holds whitespace or a control character"
        )
    return key


def _dump(key: str, value: Any, noun: str = "value") -> bytes:
    """``value`` as compact UTF-8 JSON, if it reads back equal and isn't None."""
    try:
        text = json.dumps(
            value, allow_nan=False, separators=(",", ":"), ensure_ascii=False
        )
        ok = value is not None and json.loads(text) == value
    except (TypeError, ValueError):
        ok = False
    if not ok:
        raise TypeError(
            f"the {noun} for {key!r} is not a JSON value that reads back equal"
        )
    return text.encode()


class Store:
    """JSON values by key, under ``prefix``, on the engine ``url`` names.

    Enter it with ``async with`` to open the client. Two stores on one ``memory://`` URL
    share records; on ``redis://`` each owns its connection.
    """

    DELETE: Any = _Sentinel("Store.DELETE")
    KEEP: Any = _Sentinel("Store.KEEP")

    def __init__(self, url: str, *, prefix: str, engine: Engine | None = None) -> None:
        _scheme(url)
        engine = engine if engine is not None else STORES.for_url(url)
        kind = engine if isinstance(engine, type) else type(engine)
        try:
            engine.check()
        except ImportError as error:
            if kind.__module__ == __name__:
                raise ImportError("the store needs kubed-mcp[store]") from None
            raise ImportError(
                f"the store engine {kind.__qualname__} ({_dist_of(kind)}) "
                f"can't import {error.name or 'a dependency'}"
            ) from None
        self._engine = engine
        self._url = url
        self._prefix = prefix
        self._closes = engine.closes
        self._client: Any = None
        self._reported: set[str] = set()

    async def __aenter__(self) -> Store:
        async with self._guard():
            self._client = await self._engine.open(self._url)
            if self._closes:
                try:
                    await self._client.ping()
                except BaseException:
                    await self._close()
                    raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._close()

    async def _close(self) -> None:
        client, self._client = self._client, None
        if client is not None and self._closes:
            with contextlib.suppress(Exception):
                await client.aclose()

    @asynccontextmanager
    async def _guard(self) -> AsyncIterator[None]:
        """Turn the server being unreachable into ``StoreUnavailable``, naming the host
        and the error's type, and carrying none of its text."""
        try:
            yield
        except Exception as error:
            if self._closes:
                from redis.exceptions import (
                    ConnectionError,
                    MaxConnectionsError,
                    TimeoutError,
                )

                if isinstance(error, MaxConnectionsError):
                    raise StoreUnavailable(
                        f"the store at {_masked(self._url)} has no free connection: "
                        "the pool is full; raise it with ?max_connections=N on the URL"
                    ) from None
                if isinstance(error, ConnectionError | TimeoutError):
                    raise StoreUnavailable(
                        f"the store at {_masked(self._url)} can't be reached: "
                        f"{type(error).__name__}"
                    ) from None
            raise

    def _full(self, key: str) -> str:
        return f"{self._prefix}:{key}"

    def _read(self, key: str, raw: bytes | None) -> Any:
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            if key not in self._reported:
                self._reported.add(key)
                _log.error(
                    "the store's value at %r is not JSON and reads as missing", key
                )
            return None

    async def get(self, key: str) -> Any:
        """The value at ``key``, or None when there is none or it isn't JSON."""
        full = self._full(_key(key))
        async with self._guard():
            raw = await self._client.get(full)
        return self._read(key, raw)

    async def get_many(self, keys: Iterable[str]) -> list[Any]:
        """The values at ``keys``, in order, None for each that is missing."""
        keys = [_key(key) for key in keys]
        if not keys:
            return []
        async with self._guard():
            raws = await self._client.mget(*(self._full(key) for key in keys))
        return [self._read(key, raw) for key, raw in zip(keys, raws, strict=True)]

    async def _notify(self, key: str) -> None:
        """Publish ``{"key": key}`` on ``changed:<key>``, as ``Bus.publish`` does.
        A failure is logged by its type, never raised: the write already stood."""
        try:
            async with self._guard():
                await self._client.publish(
                    _channel(self._prefix, f"changed:{key}"),
                    _dump(key, {"key": key}, "message"),
                )
        except Exception as error:  # noqa: BLE001 - the write stood; never raise
            _log.warning("store: notify for %r failed: %s", key, type(error).__name__)

    async def put(
        self, key: str, value: Any, *, ttl: float | None = None, notify: bool = False
    ) -> None:
        """Write ``value`` at ``key``, replacing what was there, expiring after ``ttl``
        seconds when given. A value that JSON doesn't read back equal is a
        ``TypeError``. With ``notify``, publish ``{"key": key}`` on ``changed:<key>``
        after the write; a failed notify is logged, never raised, and the write
        stands."""
        full = self._full(_key(key))
        ex = _ex(ttl)
        data = _dump(key, value)
        async with self._guard():
            if ex is None:
                await self._client.set(full, data)
            else:
                await self._client.set(full, data, ex=ex)
        if notify:
            await self._notify(key)

    async def delete(self, key: str, *, notify: bool = False) -> bool:
        """Remove ``key``; True when there was one. With ``notify`` and a key removed,
        publish on ``changed:<key>``; a failed notify is logged, never raised, and
        the delete stands."""
        full = self._full(_key(key))
        async with self._guard():
            removed = bool(await self._client.delete(full))
        if removed and notify:
            await self._notify(key)
        return removed

    async def update(
        self,
        key: str,
        fn: Callable[[Any], Any | Awaitable[Any]],
        *,
        ttl: float | None = None,
        create: bool = False,
        notify: bool = False,
    ) -> Any:
        """Replace the value at ``key`` with what ``fn`` makes of it, atomically.

        ``fn`` gets the value, or None when there is none (only with ``create``), and
        may be a coroutine function. It returns the new value, ``Store.DELETE`` to
        remove the key, or ``Store.KEEP`` to write nothing. When another writer changes
        the key between the read and the write, ``fn`` is called again on the new value,
        up to ten times, then ``StoreConflict``. Returns what ``fn`` returned, the value
        kept, or None for a missing key without ``create``. With ``create`` and a stored
        value that doesn't parse, ``Store.KEEP`` returns None. With ``notify``, publish
        on ``changed:<key>`` once, after the write or delete that won (never for
        ``KEEP``, a missing key or a conflict); a failed notify is logged, never
        raised, and the write stands.
        """
        full = self._full(_key(key))
        ex = _ex(ttl)
        for _ in range(_TRIES):
            async with self._guard():
                raw = await self._client.get(full)
            value = self._read(key, raw)
            if value is None and not create:
                return None
            result = fn(value)
            if inspect.isawaitable(result):
                result = await result
            if result is self.KEEP:
                return value
            if result is self.DELETE:
                op, data, result = "del", b"", None
            elif result is None:
                raise TypeError(
                    f"the update of {key!r} returned None; return Store.DELETE to "
                    "remove the key or Store.KEEP to leave it"
                )
            else:
                op, data = "set", _dump(key, result)
            expect = (b"0", b"") if raw is None else (b"1", raw)
            argv = (*expect, op, data, "" if ex is None else str(ex))
            async with self._guard():
                done = await self._client.eval(_CAS, 1, full, *argv)
            if done == 1:
                if notify:
                    await self._notify(key)
                return result
        raise StoreConflict(
            f"the store's update of {key!r} lost to another writer {_TRIES} times"
        )

    async def touch(self, key: str, ttl: float | None) -> bool:
        """Expire ``key`` ``ttl`` seconds from now, or never when ``ttl`` is None; True
        when there was a key."""
        full = self._full(_key(key))
        ex = _ex(ttl)
        async with self._guard():
            if ex is None:
                return await self._client.eval(_PERSIST, 1, full) == 1
            return bool(await self._client.expire(full, ex))

    async def keys(self, prefix: str = "") -> AsyncIterator[str]:
        """The keys that start with ``prefix``, without the store's prefix, each once.
        ``""`` lists every key. The order is the server's."""
        if not isinstance(prefix, str):
            raise TypeError(f"keys prefix must be a str; got {prefix!r}")
        match = f"{_glob(self._prefix)}:{_glob(prefix)}*"
        cut = len(self._prefix) + 1
        seen: set[str] = set()
        async with self._guard():
            async for raw in self._client.scan_iter(match=match):
                name = (raw.decode() if isinstance(raw, bytes) else raw)[cut:]
                if name not in seen:
                    seen.add(name)
                    yield name
