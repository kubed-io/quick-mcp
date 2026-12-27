"""Heartbeats (TSK-10 to TSK-12)."""

import itertools
import logging

import anyio
import pytest
from fastmcp import Client, Context, FastMCP

from kubed.mcp.tasks import heartbeat


class Ctx:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[float, float | None, str | None]] = []
        self.fail = fail

    async def report_progress(self, progress, total=None, message=None):
        self.calls.append((progress, total, message))
        if self.fail:
            raise RuntimeError("secret detail")


async def test_reports_at_once_then_every_interval() -> None:
    ctx = Ctx()
    with anyio.fail_after(5):
        async with heartbeat(ctx, every=0.05, message="working", total=9):
            assert len(ctx.calls) == 1
            await anyio.sleep(0.4)
    assert len(ctx.calls) >= 3
    assert all(c[1:] == (9, "working") for c in ctx.calls)
    values = [c[0] for c in ctx.calls]
    assert values == sorted(set(values))


async def test_progress_strictly_rises_with_a_stuck_function() -> None:
    ctx = Ctx()
    with anyio.fail_after(5):
        async with heartbeat(
            ctx, every=0.02, message=lambda: "m", progress=lambda: 1.0
        ):
            await anyio.sleep(0.15)
    values = [c[0] for c in ctx.calls]
    assert len(values) >= 3
    assert all(a < b for a, b in itertools.pairwise(values))


async def test_now_reports_at_once_and_restarts_the_timer() -> None:
    ctx = Ctx()
    with anyio.fail_after(5):
        async with heartbeat(ctx, every=0.2, message="a") as beat:
            await anyio.sleep(0.15)
            await beat.now("step 2")
            assert [c[2] for c in ctx.calls] == ["a", "step 2"]
            await anyio.sleep(
                0.12
            )  # 0.27 s in: past the first timer, before the new one
            assert len(ctx.calls) == 2
            await anyio.sleep(0.2)
            assert len(ctx.calls) >= 3


async def test_an_empty_body_gets_one_report() -> None:
    ctx = Ctx()
    with anyio.fail_after(5):
        async with heartbeat(ctx, every=0.05, message="m"):
            pass
        await anyio.sleep(0.1)
    assert len(ctx.calls) == 1


async def test_now_as_the_last_await_ends_the_block() -> None:
    class Yielding:
        async def report_progress(self, *args) -> None:
            await anyio.sleep(0)

    for _ in range(5):
        with anyio.fail_after(2):
            async with heartbeat(Yielding(), every=30, message="m") as beat:
                await anyio.sleep(0.002)
                await beat.now("done")
        assert _pending() == []


def _pending() -> list:
    import asyncio

    me = asyncio.current_task()
    return [t for t in asyncio.all_tasks() if t is not me and not t.done()]


async def test_a_raising_body_leaves_no_task() -> None:
    with anyio.fail_after(5):
        with pytest.raises(KeyError):
            async with heartbeat(Ctx(), every=0.01, message="m"):
                await anyio.sleep(0.03)
                raise KeyError("x")
        assert _pending() == []


async def test_an_outside_cancel_leaves_no_task() -> None:
    ctx = Ctx()
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:

            async def body() -> None:
                async with heartbeat(ctx, every=0.01, message="m"):
                    await anyio.sleep(10)

            tg.start_soon(body)
            await anyio.sleep(0.05)
            tg.cancel_scope.cancel()
        await anyio.sleep(0)
        assert [t for t in _pending() if "body" not in repr(t)] == []


async def test_a_slow_report_in_flight_at_exit_lands_nothing_after() -> None:
    done: list[float] = []

    class Slow:
        async def report_progress(self, progress, total=None, message=None):
            await anyio.sleep(0.1)
            done.append(progress)

    slow = Slow()
    with anyio.fail_after(5):
        # entry report is slow too; the block ends while a timed one is in flight
        async with heartbeat(slow, every=0.01, message="m"):
            await anyio.sleep(0.15)
        n = len(done)
        await anyio.sleep(0.25)
    assert len(done) == n
    assert _pending() == []


async def test_now_after_the_block_does_nothing() -> None:
    ctx = Ctx()
    with anyio.fail_after(5):
        async with heartbeat(ctx, every=30, message="m") as beat:
            pass
        await beat.now("late")
    assert [c[2] for c in ctx.calls] == ["m"]


async def test_no_report_after_the_block() -> None:
    ctx = Ctx()
    with anyio.fail_after(5):
        async with heartbeat(ctx, every=0.01, message="m"):
            await anyio.sleep(0.05)
        n = len(ctx.calls)
        await anyio.sleep(0.1)
    assert len(ctx.calls) == n


async def test_failed_report_is_swallowed_and_logged_once(records_of) -> None:
    ctx = Ctx(fail=True)
    with anyio.fail_after(5):
        async with heartbeat(ctx, every=0.02, message="m"):
            await anyio.sleep(0.12)
    warnings = [r for r in records_of("kubed.mcp.tasks") if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert len(ctx.calls) < 10
    assert "secret detail" not in warnings[0].getMessage()


async def test_a_gc_pause_warning_is_not_a_heartbeat_warning(
    caplog, records_of
) -> None:
    """A real pause on a slow runner lands in caplog mid-test; the count ignores it."""
    ctx = Ctx(fail=True)
    with anyio.fail_after(5):
        async with heartbeat(ctx, every=0.02, message="m"):
            logging.getLogger("kubed.mcp.telemetry").warning(
                "gc: a generation 2 collection paused the process for 0.60 s"
            )
            await anyio.sleep(0.12)
    assert any("generation 2" in r.getMessage() for r in caplog.records)
    warnings = [r for r in records_of("kubed.mcp.tasks") if r.levelname == "WARNING"]
    assert len(warnings) == 1


async def test_block_exception_propagates_as_itself() -> None:
    with pytest.raises(KeyError):
        async with heartbeat(Ctx(), every=0.01, message="m"):
            raise KeyError("x")


async def test_ctx_none_does_nothing() -> None:
    async with heartbeat(None, message="m") as beat:
        await beat.now("x")


@pytest.mark.parametrize("every", [0, -1])
async def test_bad_every(every) -> None:
    with pytest.raises(ValueError):
        async with heartbeat(Ctx(), every=every, message="m"):
            pass


def test_default_every_is_15() -> None:
    import inspect

    assert inspect.signature(heartbeat).parameters["every"].default == 15.0


async def test_a_real_client_gets_progress_notifications() -> None:
    app = FastMCP("t")

    @app.tool
    async def slow(ctx: Context) -> str:
        async with heartbeat(ctx, every=0.02, message="waiting"):
            await anyio.sleep(0.15)
        return "done"

    seen: list[tuple[float, float | None, str | None]] = []

    async def on_progress(progress, total, message):
        seen.append((progress, total, message))

    with anyio.fail_after(10):
        async with Client(app, progress_handler=on_progress) as client:
            result = await client.call_tool("slow", {})
    assert result.data == "done"
    assert len(seen) >= 3 and seen[0][2] == "waiting"
