"""The ``/ready`` probe: every component's ``ready()``, bounded, concurrent, cached."""

from __future__ import annotations

import logging

import anyio
import httpx2 as httpx
import pytest
from starlette.testclient import TestClient

from kubed.mcp import Component, QuickMCP, Readiness
from kubed.mcp import health as health_module
from kubed.mcp.health import HealthComponent

pytestmark = pytest.mark.unit


def _server(*components, **environ) -> QuickMCP:
    return QuickMCP("t", environ=environ, components=list(components))


def _answer(*components, **environ) -> tuple[int, dict]:
    with TestClient(_server(*components, **environ).server.http_app()) as client:
        got = client.get("/ready")
    return got.status_code, got.json()


class Backend(Component):
    name = "backend"

    def __init__(self, status="ok", detail=None) -> None:
        self.status = status
        self.detail = detail

    async def ready(self, section):
        return Readiness(status=self.status, detail=self.detail)


def test_ready_is_200_with_each_components_answer() -> None:
    assert _answer(Backend()) == (
        200,
        {"status": "ok", "components": {"backend": {"status": "ok", "detail": None}}},
    )


def test_a_degraded_component_still_answers_200() -> None:
    code, body = _answer(Backend("degraded", "slow"))
    assert (code, body["status"]) == (200, "degraded")
    assert body["components"]["backend"]["detail"] == "slow"


def test_a_failed_component_answers_503() -> None:
    class Other(Backend):
        name = "other"

    code, body = _answer(Backend("failed"), Other("degraded"))
    assert (code, body["status"]) == (503, "failed")


def test_a_ready_that_raises_is_failed_by_its_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Raising(Component):
        async def ready(self, section):
            raise OSError("secret-text")

    with caplog.at_level(logging.DEBUG, logger="kubed.mcp.health"):
        code, body = _answer(Raising())
    assert code == 503
    assert body["components"]["Raising"] == {
        "status": "failed",
        "detail": "raised OSError",
    }
    assert "Raising ready() raised OSError" in caplog.text
    assert "secret-text" not in caplog.text
    assert all("secret-text" not in r.getMessage() for r in caplog.records)
    assert all(r.exc_info is None for r in caplog.records)


def test_a_ready_that_returns_none_is_left_out() -> None:
    assert _answer(Component()) == (200, {"status": "ok", "components": {}})


def test_ready_is_503_before_started_without_running_ready() -> None:
    class Never(Component):
        async def ready(self, section):
            raise AssertionError("ready was called")

    client = TestClient(_server(Never()).server.http_app())
    got = client.get("/ready")
    assert (got.status_code, got.json()) == (
        503,
        {"status": "failed", "components": {}},
    )


async def test_a_slow_ready_times_out_and_the_others_run_at_once() -> None:
    # Ordering, not a wall clock: a slow runner stretches every time here, but not the order.
    marks: dict[str, float] = {}

    class Slow(Component):
        name = "slow"

        async def ready(self, section):
            marks["slow_start"] = anyio.current_time()
            try:
                await anyio.sleep(10)
            finally:
                marks["slow_end"] = anyio.current_time()

    class Quick(Component):
        async def ready(self, section):
            marks.setdefault("quick_start", anyio.current_time())
            await anyio.sleep(0.1)
            marks["quick_end"] = anyio.current_time()
            return Readiness(status="ok")

    class Quick2(Quick):
        pass

    mcp = _server(Slow(), Quick(), Quick2(), HealthComponent(ready_timeout=0.2))
    app = mcp.server.http_app()
    transport = httpx.ASGITransport(app=app)
    done = anyio.Event()

    async def enter() -> None:
        async with app.router.lifespan_context(app):
            await done.wait()

    async with anyio.create_task_group() as tg:
        tg.start_soon(enter)
        await anyio.sleep(0.05)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://t"
        ) as client:
            with anyio.fail_after(5):
                start = anyio.current_time()
                got = await client.get("/ready")
                took = anyio.current_time() - start
        done.set()
    # The timeout cut the 10 s sleep short, with a wide margin for a slow runner.
    assert took < 5
    # The quick checks and the slow one were in flight together, in either start order.
    assert marks["quick_start"] < marks["slow_end"]
    assert marks["slow_start"] < marks["quick_end"]
    body = got.json()
    assert (got.status_code, body["status"]) == (503, "failed")
    assert body["components"]["slow"] == {
        "status": "failed",
        "detail": "timed out after 0.2s",
    }
    assert body["components"]["Quick"]["status"] == "ok"
    assert body["components"]["Quick2"]["status"] == "ok"


def test_an_answer_is_reused_for_the_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(health_module, "clock", lambda: now[0])
    calls = []

    class Counting(Component):
        async def ready(self, section):
            calls.append(1)
            return Readiness(status="ok")

    with TestClient(_server(Counting()).server.http_app()) as client:
        client.get("/ready")
        now[0] = 101.0
        client.get("/ready")
        assert len(calls) == 1
        now[0] = 102.5
        client.get("/ready")
        assert len(calls) == 2

    calls.clear()
    with TestClient(
        _server(Counting(), HealthComponent(ready_ttl=0)).server.http_app()
    ) as client:
        client.get("/ready")
        client.get("/ready")
    assert len(calls) == 2


async def test_concurrent_probes_share_one_run() -> None:
    gate = anyio.Event()
    calls = []

    class Waiting(Component):
        async def ready(self, section):
            calls.append(1)
            await gate.wait()
            return Readiness(status="ok")

    app = _server(Waiting()).server.http_app()
    transport = httpx.ASGITransport(app=app)
    done = anyio.Event()
    answers: list[tuple[int, dict]] = []

    async def enter() -> None:
        async with app.router.lifespan_context(app):
            await done.wait()

    async def probe(client) -> None:
        got = await client.get("/ready")
        answers.append((got.status_code, got.json()))

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(enter)
            await anyio.sleep(0.05)
            async with (
                httpx.AsyncClient(transport=transport, base_url="http://t") as client,
                anyio.create_task_group() as probes,
            ):
                for _ in range(10):
                    probes.start_soon(probe, client)
                await anyio.sleep(0.2)
                gate.set()
            done.set()
    assert len(calls) == 1
    assert len(answers) == 10
    assert all(a == answers[0] for a in answers)
    assert answers[0][0] == 200


async def test_concurrent_probes_share_one_run_at_ttl_zero() -> None:
    gate = anyio.Event()
    calls = []

    class Waiting(Component):
        async def ready(self, section):
            calls.append(1)
            await gate.wait()
            return Readiness(status="ok")

    app = _server(Waiting(), HealthComponent(ready_ttl=0)).server.http_app()
    transport = httpx.ASGITransport(app=app)
    done = anyio.Event()
    answers: list[int] = []

    async def enter() -> None:
        async with app.router.lifespan_context(app):
            await done.wait()

    async def probe(client) -> None:
        answers.append((await client.get("/ready")).status_code)

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(enter)
            await anyio.sleep(0.05)
            async with (
                httpx.AsyncClient(transport=transport, base_url="http://t") as client,
                anyio.create_task_group() as probes,
            ):
                for _ in range(10):
                    probes.start_soon(probe, client)
                await anyio.sleep(0.2)
                gate.set()
            done.set()
    assert len(calls) == 1
    assert answers == [200] * 10


def test_two_servers_keep_separate_readiness_caches() -> None:
    class Counting(Component):
        def __init__(self, status) -> None:
            self.status = status
            self.calls = 0

        async def ready(self, section):
            self.calls += 1
            return Readiness(status=self.status)

    good, bad = Counting("ok"), Counting("failed")
    with (
        TestClient(_server(good).server.http_app()) as one,
        TestClient(_server(bad).server.http_app()) as two,
    ):
        assert one.get("/ready").status_code == 200
        assert two.get("/ready").status_code == 503
        assert one.get("/ready").status_code == 200
        assert two.get("/ready").status_code == 503
    assert (good.calls, bad.calls) == (1, 1)


async def test_a_cancelled_probe_leaves_the_lock_free_and_the_cache_unset() -> None:
    gate = anyio.Event()
    calls = []

    class Waiting(Component):
        async def ready(self, section):
            calls.append(1)
            await gate.wait()
            return Readiness(status="ok")

    app = _server(Waiting()).server.http_app()
    transport = httpx.ASGITransport(app=app)
    done = anyio.Event()

    async def enter() -> None:
        async with app.router.lifespan_context(app):
            await done.wait()

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(enter)
            await anyio.sleep(0.05)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://t"
            ) as client:
                with anyio.move_on_after(0.1) as scope:
                    await client.get("/ready")
                assert scope.cancelled_caught
                gate.set()
                again = await client.get("/ready")
            assert again.status_code == 200
            done.set()
    # Not served from a cache the cancelled run left, and not stuck behind its lock.
    assert len(calls) == 2


def test_a_ready_that_returns_a_dict_is_validated() -> None:
    class Dict(Component):
        async def ready(self, section):
            return {"status": "ok"}

    code, body = _answer(Dict())
    assert (code, body["components"]["Dict"]) == (
        200,
        {"status": "ok", "detail": None},
    )


def test_a_ready_that_returns_a_bad_value_fails_only_that_component(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Bad(Component):
        async def ready(self, section):
            return {"status": "fine"}

    with caplog.at_level(logging.DEBUG, logger="kubed.mcp.health"):
        code, body = _answer(Bad(), Backend())
    assert code == 503
    assert body["components"]["Bad"] == {
        "status": "failed",
        "detail": "raised ValidationError",
    }
    assert body["components"]["backend"]["status"] == "ok"
    assert "Bad ready() raised ValidationError" in caplog.text


def test_a_servers_own_ttl_reuses_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(health_module, "clock", lambda: now[0])
    calls = []

    class Counting(Component):
        async def ready(self, section):
            calls.append(1)
            return Readiness(status="ok")

    with TestClient(
        _server(Counting(), HealthComponent(ready_ttl=30)).server.http_app()
    ) as client:
        client.get("/ready")
        now[0] = 125.0
        client.get("/ready")
        assert len(calls) == 1
        now[0] = 131.0
        client.get("/ready")
        assert len(calls) == 2


def test_a_new_lifespan_does_not_answer_from_the_last_ones_cache() -> None:
    backend = Backend()
    app = _server(backend, HealthComponent(ready_ttl=30)).server.http_app()
    with TestClient(app) as client:
        assert client.get("/ready").status_code == 200
    backend.status = "failed"
    with TestClient(app) as client:
        assert client.get("/ready").status_code == 503
