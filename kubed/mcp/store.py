"""A store of JSON values, on ``memory://`` or ``redis://``.

A ``Store`` keeps one JSON value per key, every key under the store's prefix, on
burner-redis (``memory://``) or a Redis server (``redis://``, ``rediss://``). It
imports no engine at module level: the engine's module is imported when a ``Store`` is
built, and needs ``kubed-mcp[store]``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import unicodedata
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from typing import Any

from ._builtins import _scheme

__all__ = ["Store", "StoreConflict", "StoreUnavailable"]

_log = logging.getLogger("kubed.mcp.store")

# One memory engine per URL and event loop: burner-redis is loop-affine, so an engine
# is never handed to a loop it was not made on.
_engines: dict[tuple[str, int], tuple[asyncio.AbstractEventLoop, Any]] = {}


class StoreUnavailable(RuntimeError):
    """The store's server can't be reached."""


class StoreConflict(RuntimeError):
    """An update lost to another writer on every try."""


def _masked(url: str) -> str:
    """``url`` with its credentials hidden, for a message: the whole userinfo, and a
    ``password`` or ``username`` query value, become ``***``."""
    scheme, sep, rest = url.partition("://")
    if not sep or scheme == "memory":
        return url
    end = next((i for i, c in enumerate(rest) if c in "/?#"), len(rest))
    authority, tail = rest[:end], rest[end:]
    if "@" in authority:
        authority = "***@" + authority.rpartition("@")[2]
    path, mark, query = tail.partition("?")
    query = re.sub(r"(?i)((?:^|&)(?:password|username)=)[^&#]*", r"\1***", query)
    return f"{scheme}://{authority}{path}{mark}{query}"


async def _engine(url: str) -> Any:
    """The client for ``url``: the shared burner-redis of this event loop on
    ``memory://``, a new ``redis.asyncio`` client on ``redis://``, which the caller
    closes."""
    if _scheme(url) != "memory":
        import redis.asyncio

        return redis.asyncio.Redis.from_url(url)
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
    return max(1, math.ceil(ttl))


def _key(key: Any) -> str:
    if not isinstance(key, str):
        raise TypeError(f"store key must be a str; got {key!r}")
    if not key or any(c.isspace() or unicodedata.category(c) == "Cc" for c in key):
        raise ValueError(
            f"store key {key!r} is empty or holds whitespace or a control character"
        )
    return key


def _dump(key: str, value: Any) -> bytes:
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
            f"the value for {key!r} is not a JSON value that reads back equal"
        )
    return text.encode()


class Store:
    """JSON values by key, under ``prefix``, on the engine ``url`` names.

    Enter it with ``async with`` to open the client. Two stores on one ``memory://`` URL
    share records; on ``redis://`` each owns its connection.
    """

    def __init__(self, url: str, *, prefix: str) -> None:
        scheme = _scheme(url)
        try:
            if scheme == "memory":
                import burner_redis  # noqa: F401
            else:
                import redis.asyncio  # noqa: F401
        except ImportError:
            raise ImportError("the store needs kubed-mcp[store]") from None
        self._url = url
        self._prefix = prefix
        self._scheme = scheme
        self._client: Any = None
        self._reported: set[str] = set()

    async def __aenter__(self) -> Store:
        async with self._guard():
            self._client = await _engine(self._url)
            if self._scheme != "memory":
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
        if client is not None and self._scheme != "memory":
            with contextlib.suppress(Exception):
                await client.aclose()

    @asynccontextmanager
    async def _guard(self) -> AsyncIterator[None]:
        """Turn the server being unreachable into ``StoreUnavailable``, naming the host
        and the error's type, and carrying none of its text."""
        try:
            yield
        except Exception as error:
            if self._scheme != "memory":
                from redis.exceptions import ConnectionError, TimeoutError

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

    async def put(self, key: str, value: Any, *, ttl: float | None = None) -> None:
        """Write ``value`` at ``key``, replacing what was there, expiring after ``ttl``
        seconds when given. A value that JSON doesn't read back equal is a
        ``TypeError``."""
        full = self._full(_key(key))
        ex = _ex(ttl)
        data = _dump(key, value)
        async with self._guard():
            if ex is None:
                await self._client.set(full, data)
            else:
                await self._client.set(full, data, ex=ex)

    async def delete(self, key: str) -> bool:
        """Remove ``key``; True when there was one."""
        full = self._full(_key(key))
        async with self._guard():
            return bool(await self._client.delete(full))
