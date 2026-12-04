"""The one Redis a server keeps everything on: the ``redis`` section and ``Redis``.

``RedisSettings`` holds the connection's parts and computes the secret ``url`` from
them. ``Redis`` is the container singleton that builds clients from the parts, on first
use. No ``redis`` module is imported until a client is asked for, and that needs
``kubed-mcp[store]``.
"""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from pydantic import SecretStr

from ._config import Config, Field, config

if TYPE_CHECKING:
    import redis as sync_redis
    import redis.asyncio as async_redis

__all__ = ["Redis", "RedisSettings"]


@config("redis")
class RedisSettings(Config):
    """The one standalone Redis server a server's store, bus and tasks share.

    The connection URL is computed from these parts as ``url``; it is no item.
    """

    host: str = Field(
        "localhost",
        min_length=1,
        doc="The Redis server's host.",
        env="REDIS_HOST",
        arg="--redis-host",
    )
    port: int = Field(
        6379,
        ge=1,
        le=65535,
        doc="The Redis server's port.",
        env="REDIS_PORT",
        arg="--redis-port",
    )
    db: int = Field(
        0,
        ge=0,
        doc="The database number.",
        env="REDIS_DB",
        arg="--redis-db",
    )
    username: str | None = Field(
        None,
        doc="The ACL user to sign in as; none signs in with the password alone.",
        env="REDIS_USERNAME",
        arg="--redis-username",
    )
    password: SecretStr | None = Field(
        None,
        doc="The password.",
        env="REDIS_PASSWORD",
        arg="--redis-password",
    )
    ssl: bool = Field(
        False,
        doc="Whether to connect over TLS.",
        env="REDIS_SSL",
        arg="--redis-ssl",
    )

    @property
    def url(self) -> SecretStr:
        """``redis://`` (``rediss://`` with ``ssl``) from the parts, the username and
        password percent-encoded."""
        userinfo = ""
        if self.username is not None:
            userinfo += quote(self.username, safe="")
        if self.password is not None:
            userinfo += ":" + quote(self.password.get_secret_value(), safe="")
        if userinfo:
            userinfo += "@"
        scheme = "rediss" if self.ssl else "redis"
        return SecretStr(f"{scheme}://{userinfo}{self.host}:{self.port}/{self.db}")


class Redis:
    """Clients of the server's Redis, each built from the section's parts on first use.

    ``client()`` and ``subscriber()`` give the running event loop's two async clients,
    with a pool each, kept for the loop; ``sync_client()`` gives the process's one sync
    client. Entering it does nothing; leaving it closes what it built and the next use
    builds again.
    """

    def __init__(self, settings: RedisSettings) -> None:
        self._settings = settings
        # id(loop) -> (loop, client, subscriber); an entry whose loop closed is dropped.
        self._loops: dict[
            int,
            tuple[
                asyncio.AbstractEventLoop,
                async_redis.Redis | None,
                async_redis.Redis | None,
            ],
        ] = {}
        self._sync: sync_redis.Redis | None = None
        self._lock = threading.Lock()

    @property
    def address(self) -> str:
        """``host:port``, for messages."""
        return f"{self._settings.host}:{self._settings.port}"

    def _kwargs(self) -> dict[str, Any]:
        s = self._settings
        return {
            "host": s.host,
            "port": s.port,
            "db": s.db,
            "username": s.username,
            "password": s.password.get_secret_value() if s.password else None,
            "ssl": s.ssl,
        }

    def _import(self) -> tuple[Any, Any]:
        try:
            import redis as sync
            import redis.asyncio as aio
        except ImportError:
            raise ImportError("the store needs kubed-mcp[store]") from None
        return sync, aio

    def _slot(self, loop: asyncio.AbstractEventLoop, index: int) -> Any:
        """The running loop's client at ``index`` (1 client, 2 subscriber), built when
        missing. Entries of closed loops are dropped first."""
        _, aio = self._import()
        with self._lock:
            for key in [k for k, v in self._loops.items() if v[0].is_closed()]:
                del self._loops[key]
            entry = self._loops.get(id(loop), (loop, None, None))
            if entry[index] is None:
                built = aio.Redis(**self._kwargs())
                entry = tuple(built if i == index else v for i, v in enumerate(entry))
                self._loops[id(loop)] = entry  # type: ignore[assignment]
            return entry[index]

    async def client(self) -> async_redis.Redis:
        """The running loop's async client, built the first time the loop asks."""
        return self._slot(asyncio.get_running_loop(), 1)

    async def subscriber(self) -> async_redis.Redis:
        """The running loop's second async client, with a pool of its own, for
        connections held open."""
        return self._slot(asyncio.get_running_loop(), 2)

    def sync_client(self) -> sync_redis.Redis:
        """The process's one sync client, safe to use from threads."""
        sync, _ = self._import()
        with self._lock:
            if self._sync is None:
                self._sync = sync.Redis(**self._kwargs())
            return self._sync

    async def aclose(self) -> None:
        """Close the running loop's clients and the sync client, and forget every
        client: one of another open loop can't be awaited from this one."""
        with self._lock:
            entries = list(self._loops.items())
            self._loops.clear()
            sync, self._sync = self._sync, None
        loop = asyncio.get_running_loop()
        for _, (owner, *clients) in entries:
            if owner is loop:
                for client in clients:
                    if client is not None:
                        await client.aclose()
        if sync is not None:
            sync.close()

    async def __aenter__(self) -> Redis:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()
