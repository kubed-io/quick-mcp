"""Fixtures shared by every test."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from uuid import uuid4

import pytest

import kubed.mcp._config
from kubed.mcp import request
from kubed.mcp._config import _compose


@pytest.fixture(autouse=True)
def forget_warnings():
    """Warn-once is process-wide: each test starts having warned of nothing."""
    request._warned.clear()
    yield


@pytest.fixture(autouse=True)
def no_config_from_the_runner(monkeypatch):
    """A server built without ``environ=`` reads ``CONFIG_FILE`` and the built-in
    sections' env vars from the process (``TRANSPORT``, ``HOST``, ``PORT``,
    ``LOG_LEVEL`` and the ``TELEMETRY_*``, ``DELIVERY_*`` and ``STORE_*`` ones, which
    ``_compose([]).items`` yields), and a CI runner may have set any of them: each test
    starts with none of them set."""
    monkeypatch.delenv("CONFIG_FILE", raising=False)
    for item in _compose([]).items:
        if item.env is not None:
            monkeypatch.delenv(item.env, raising=False)


@pytest.fixture(autouse=True)
def no_probe(request, monkeypatch):
    """No Pyroscope probe, unless the test is marked ``probe``.

    Autouse because the fake pyroscope's addresses are real hostnames, which a started
    probe would look up and connect to.
    """
    if request.node.get_closest_marker("probe"):
        return
    monkeypatch.setattr("kubed.mcp.telemetry._start_probe", lambda address: None)


@pytest.fixture
def no_builtins(monkeypatch):
    """No built-in sections, for tests of composition that name their own ``PORT`` or
    ``telemetry`` key, or assert a composition's exact keys. A ``QuickMCP`` can't be
    built under it: it reads the built-in sections by class."""
    monkeypatch.setattr(kubed.mcp._config, "_builtin_sections", lambda: ())


@pytest.fixture
def ran(monkeypatch, root_logging) -> list[dict]:
    """FastMCP's run, recorded. ``run()`` sets the root level, which is put back."""
    calls: list[dict] = []
    monkeypatch.setattr(
        "fastmcp.FastMCP.run", lambda self, **kwargs: calls.append(kwargs)
    )
    return calls


@pytest.fixture
def root_logging(monkeypatch):
    """The root logger's level and handlers, put back after the test.

    The level goes back through ``setLevel``, which clears every logger's cache of what
    it is enabled for.
    """
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", list(root.handlers))
    level = root.level
    yield root
    root.setLevel(level)


@pytest.fixture(params=["memory", "redis"])
def store_url(request) -> str:
    """The URL a ``Store`` test runs on: ``memory://``, and the Redis that
    ``STORE_TEST_REDIS_URL`` names, which skips its leg when it is unset."""
    if request.param == "memory":
        return "memory://"
    url = os.environ.get("STORE_TEST_REDIS_URL")
    if not url:
        pytest.skip("STORE_TEST_REDIS_URL is not set")
    return url


@pytest.fixture
async def store(store_url):
    """An entered ``Store`` under a prefix of its own, its keys deleted after the test."""
    from kubed.mcp.store import Store

    prefix = f"t{uuid4().hex[:12]}"
    async with Store(store_url, prefix=prefix) as entered:
        yield entered
        client = entered._client
        keys = [key async for key in client.scan_iter(match=f"{prefix}:*")]
        if keys:
            await client.delete(*keys)


@pytest.fixture
async def bus(store_url):
    """An entered ``Bus`` under a prefix of its own. Nothing is kept, so nothing is deleted."""
    from kubed.mcp.bus import Bus

    async with Bus(store_url, prefix=f"t{uuid4().hex[:12]}") as entered:
        yield entered


@pytest.fixture
def bounded():
    async def run(awaitable, seconds: float = 5.0):
        return await asyncio.wait_for(awaitable, seconds)

    return run


@pytest.fixture
def within():
    async def poll(fn, seconds: float = 5.0):
        deadline = asyncio.get_running_loop().time() + seconds
        while True:
            value = fn()
            if inspect.isawaitable(value):
                value = await value
            if value:
                return value
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError(f"not met within {seconds} seconds")
            await asyncio.sleep(0.02)

    return poll


@pytest.fixture
def silent():
    async def check(messages, seconds: float = 0.3):
        """Nothing arrives on ``messages`` within ``seconds``. Use it last: it cancels a read."""
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(anext(messages), seconds)

    return check
