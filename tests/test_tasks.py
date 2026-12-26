"""``TasksComponent``: FastMCP's ``TasksExtension`` on the store's engine."""

from __future__ import annotations

import asyncio
import inspect
import logging
import sys
import time
from datetime import timedelta
from uuid import uuid4

import anyio
import pytest
from docket import Perpetual
from fastmcp import Client
from fastmcp.utilities.tests import asgi_server
from fastmcp_tasks import TasksExtension
from fastmcp_tasks.client import call_tool_task
from gateway_server import over_http
from mcp.shared.exceptions import MCPError
from pydantic import SecretStr

import kubed.mcp.tasks
from kubed.mcp import ConfigError, Inject, QuickMCP, config_schema
from kubed.mcp.components import Component
from kubed.mcp.inject import lookup
from kubed.mcp.protocol import INTERNAL_ERROR
from kubed.mcp.request import request_values
from kubed.mcp.store import STORES, MemoryEngine, Store
from kubed.mcp.tasks import Docket, TasksComponent

pytestmark = pytest.mark.unit

REDIS_HOST_NAME = "localhost"


class _Other(MemoryEngine):
    pass


def settings_of(mcp):
    (ext,) = [
        e for e in mcp.server._extensions.values() if isinstance(e, TasksExtension)
    ]
    return ext.docket_settings


def with_tool(mcp):
    @mcp.tool(task=True)
    async def answer() -> int:
        return 42

    return mcp


def test_the_arguments_have_their_defaults_and_set_in_code():
    parameters = inspect.signature(TasksComponent).parameters
    assert parameters["concurrency"].default == 10
    assert parameters["check_interval"].default == 0.05
    assert parameters["execution_ttl"].default == 900
    assert parameters["encryption_key"].default is None
    mcp = QuickMCP(
        "t",
        components=[TasksComponent(concurrency=3, check_interval=1, execution_ttl=60)],
        environ={},
    )
    s = settings_of(mcp)
    assert (s.concurrency, s.minimum_check_interval, s.execution_ttl) == (
        3,
        timedelta(seconds=1),
        timedelta(seconds=60),
    )


_NOT_ABOVE_0 = "must be a finite number of seconds above 0, got"
_TOO_LARGE = "is too large, got"
_EMPTY_KEY = "encryption_key= is empty: pass None to leave the snapshots unencrypted"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"concurrency": 0}, "concurrency= must be 1 or more, got 0"),
        ({"concurrency": True}, "concurrency= takes an int, got bool"),
        ({"concurrency": 2.0}, "concurrency= takes an int, got float"),
        ({"check_interval": 0}, f"check_interval= {_NOT_ABOVE_0} 0"),
        ({"check_interval": -1}, f"check_interval= {_NOT_ABOVE_0} -1"),
        ({"check_interval": float("inf")}, f"check_interval= {_NOT_ABOVE_0} inf"),
        ({"check_interval": float("nan")}, f"check_interval= {_NOT_ABOVE_0} nan"),
        ({"check_interval": "1"}, "check_interval= takes a number of seconds, got str"),
        (
            {"check_interval": False},
            "check_interval= takes a number of seconds, got bool",
        ),
        ({"execution_ttl": 0}, f"execution_ttl= {_NOT_ABOVE_0} 0"),
        ({"execution_ttl": 1e15}, f"execution_ttl= {_TOO_LARGE} 1000000000000000.0"),
        (
            {"check_interval": 10**400},
            f"check_interval= {_TOO_LARGE} {10**400!r}",
        ),
        (
            {"check_interval": -(10**400)},
            f"check_interval= {_NOT_ABOVE_0} {-(10**400)!r}",
        ),
        (
            {"execution_ttl": None},
            "execution_ttl= takes a number of seconds, got NoneType",
        ),
        ({"encryption_key": 3}, "encryption_key= takes a str or a SecretStr, got int"),
        ({"encryption_key": ""}, _EMPTY_KEY),
        ({"encryption_key": SecretStr("")}, _EMPTY_KEY),
    ],
)
def test_a_bad_argument_is_a_value_error(kwargs, message):
    with pytest.raises(ValueError) as raised:
        TasksComponent(**kwargs)
    assert str(raised.value) == message


def test_there_is_no_tasks_section_and_no_tasks_env(tmp_path):
    with pytest.raises(ConfigError) as removed:
        QuickMCP(
            "t",
            components=[TasksComponent()],
            environ={
                "TASKS_CONCURRENCY": "1",
                "TASKS_URL": f"redis://{REDIS_HOST_NAME}:6379/0",
                "TASKS_NAME": "n",
            },
        )
    text = str(removed.value)
    lines = [
        "  the environment (env TASKS_URL): no item reads it any more; "
        "the tasks run on the store's engine (STORE_ENGINE, REDIS_*)",
        "  the environment (env TASKS_NAME): no item reads it any more; "
        "Docket is named <store prefix>-tasks (STORE_PREFIX)",
        "  the environment (env TASKS_CONCURRENCY): no item reads it any more; "
        "pass TasksComponent(concurrency=...) in code",
    ]
    positions = [text.index(line) for line in lines]
    assert positions == sorted(positions)
    assert REDIS_HOST_NAME not in text

    mcp = QuickMCP("t", components=[TasksComponent()], environ={})
    s = settings_of(mcp)
    assert (s.url, s.name, s.concurrency) == ("memory://", "t-tasks", 10)
    assert not hasattr(mcp.config, "tasks")
    assert not [key for key in mcp.config_sources if key.startswith("tasks")]
    assert "tasks" not in config_schema()["properties"]

    path = tmp_path / "c.yaml"
    path.write_text("tasks: {concurrency: 3}\n")
    with pytest.raises(ConfigError) as from_file:
        QuickMCP("t", components=[TasksComponent()], environ={"CONFIG_FILE": str(path)})
    assert f"tasks (file {path})" in str(from_file.value)
    assert "Extra inputs are not permitted" in str(from_file.value)

    with pytest.raises(ConfigError) as from_code:
        QuickMCP(
            "t",
            components=[TasksComponent()],
            config={"tasks": {"concurrency": 3}},
        )
    assert "tasks (code): Extra inputs are not permitted" in str(from_code.value)


def test_the_backend_follows_the_stores_engine():
    mcp = QuickMCP(
        "t",
        components=[TasksComponent()],
        environ={"STORE_PREFIX": "base"},
    )
    s = settings_of(mcp)
    assert (
        s.url,
        s.name,
        s.concurrency,
        s.minimum_check_interval,
        s.execution_ttl,
    ) == (
        "memory://",
        "base-tasks",
        10,
        timedelta(seconds=0.05),
        timedelta(seconds=900),
    )
    assert (
        settings_of(QuickMCP("t", components=[TasksComponent()], environ={})).name
        == "t-tasks"
    )
    on_redis = {
        "STORE_ENGINE": "redis",
        "REDIS_HOST": REDIS_HOST_NAME,
        "REDIS_PORT": "6380",
        "REDIS_DB": "3",
    }
    plain = settings_of(QuickMCP("t", components=[TasksComponent()], environ=on_redis))
    assert (plain.url, plain.name) == (f"redis://{REDIS_HOST_NAME}:6380/3", "t-tasks")
    secured = QuickMCP(
        "t",
        components=[TasksComponent()],
        environ=on_redis
        | {
            "REDIS_USERNAME": "u",
            "REDIS_PASSWORD": "p@ss/w:rd%",
            "REDIS_SSL": "true",
        },
    )
    url = settings_of(secured).url
    assert url == f"rediss://u:p%40ss%2Fw%3Ard%25@{REDIS_HOST_NAME}:6380/3"
    assert url == secured.config.redis.url.get_secret_value()


def test_an_engine_that_is_not_memory_or_redis_is_refused():
    with STORES.add("mc", _Other):
        with pytest.raises(ValueError) as raised:
            QuickMCP("t", components=[TasksComponent()], environ={"STORE_ENGINE": "mc"})
        assert str(raised.value) == (
            "TasksComponent runs Docket on the memory or redis store engine, not 'mc'"
        )
        QuickMCP("t", environ={"STORE_ENGINE": "mc"})


def test_fastmcp_docket_variables_are_never_read(monkeypatch):
    for name, value in {
        "URL": "redis://example.com:6379/0",
        "NAME": "other",
        "CONCURRENCY": "99",
        "MINIMUM_CHECK_INTERVAL": "9",
        "EXECUTION_TTL": "9",
    }.items():
        monkeypatch.setenv(f"FASTMCP_DOCKET_{name}", value)
    s = settings_of(QuickMCP("t", components=[TasksComponent()], environ={}))
    assert (s.url, s.name, s.concurrency) == ("memory://", "t-tasks", 10)
    assert (s.minimum_check_interval, s.execution_ttl) == (
        timedelta(seconds=0.05),
        timedelta(seconds=900),
    )


@pytest.mark.parametrize("name", ["before_drain", "carry", "work"])
def test_a_non_callable_is_refused(name):
    value = ["nope"] if name != "carry" else "nope"
    with pytest.raises(TypeError, match=name):
        TasksComponent(**{name: value})


async def test_the_encryption_key_is_the_arguments(monkeypatch):
    from fastmcp_tasks.encryption import snapshot_codec
    from fastmcp_tasks.settings import tasks_settings

    monkeypatch.setattr(tasks_settings, "encryption_key", SecretStr("from-the-env"))
    key = "k" * 32
    mcp = with_tool(
        QuickMCP("t", components=[TasksComponent(encryption_key=key)], environ={})
    )
    async with asgi_server(mcp.server) as running:
        assert tasks_settings.encryption_key.get_secret_value() == key
        # the reach itself: fastmcp-tasks encrypts its snapshots with this key
        assert snapshot_codec().protected is True
        async with Client(running.transport()) as client:
            task = await call_tool_task(client, "answer")
            assert (await task.result()).data == 42
    assert tasks_settings.encryption_key.get_secret_value() == "from-the-env"

    wrapped = with_tool(
        QuickMCP(
            "t",
            components=[TasksComponent(encryption_key=SecretStr(key))],
            environ={},
        )
    )
    async with asgi_server(wrapped.server):
        assert tasks_settings.encryption_key.get_secret_value() == key
        assert snapshot_codec().protected is True
    assert tasks_settings.encryption_key.get_secret_value() == "from-the-env"

    plain = with_tool(QuickMCP("t", components=[TasksComponent()], environ={}))
    async with asgi_server(plain.server):
        assert tasks_settings.encryption_key is None
    assert tasks_settings.encryption_key.get_secret_value() == "from-the-env"


async def test_the_key_never_reaches_the_boot_line_or_a_repr(caplog):
    caplog.set_level(logging.INFO)
    component = TasksComponent(encryption_key="s3cret-key")
    async with Client(QuickMCP("t", components=[component], environ={}).server):
        pass
    assert "config: all defaults" in caplog.text
    assert "encryption_key" not in caplog.text
    assert "s3cret-key" not in caplog.text
    assert "s3cret-key" not in repr(component)
    assert "s3cret-key" not in repr(vars(component))
    assert component._encryption_key.get_secret_value() == "s3cret-key"


async def test_a_task_runs_over_http():
    mcp = with_tool(QuickMCP("t", components=[TasksComponent()], environ={}))
    async with (
        asgi_server(mcp.server) as running,
        Client(running.transport()) as client,
    ):
        task = await call_tool_task(client, "answer")
        assert (await task.result()).data == 42


async def test_a_client_without_the_extension_waits_for_the_result():
    mcp = with_tool(QuickMCP("t", components=[TasksComponent()], environ={}))
    async with Client(mcp.server) as client:
        assert (await client.call_tool("answer")).data == 42


async def test_a_task_tool_without_the_component_fails_at_start():
    mcp = with_tool(QuickMCP("t", environ={}))
    with pytest.raises(Exception):  # noqa: B017
        async with Client(mcp.server):
            pass


async def test_the_worker_turns_at_the_check_interval():
    mcp = with_tool(
        QuickMCP("t", components=[TasksComponent(check_interval=0.2)], environ={})
    )
    async with Client(mcp.server):
        worker = mcp.server._worker
        assert (
            worker.minimum_check_interval
            == worker.scheduling_resolution
            == timedelta(seconds=0.2)
        )


async def test_a_server_with_no_task_tool_warns_nothing(caplog):
    caplog.set_level(logging.DEBUG, logger="kubed.mcp.tasks")
    mcp = QuickMCP("t", components=[TasksComponent()], environ={})
    async with Client(mcp.server):
        pass
    assert [r for r in caplog.records if r.name == "kubed.mcp.tasks"] == []


async def test_a_worker_without_a_resolution_warns(caplog, monkeypatch):
    caplog.set_level(logging.WARNING, logger="kubed.mcp.tasks")
    mcp = with_tool(QuickMCP("t", components=[TasksComponent()], environ={}))
    (ext,) = [
        e for e in mcp.server._extensions.values() if isinstance(e, TasksExtension)
    ]

    class Bare:
        pass

    monkeypatch.setattr(mcp.server, "_worker", Bare())
    ext._set_resolution()
    assert "scheduling resolution stays docket's default" in caplog.text


async def _listed(store):
    return [key async for key in store.keys("")]


async def test_the_store_never_sees_dockets_keys(engine, store_environ):
    # On memory the Store and Docket are separate in-process backends, so that leg
    # only smoke-tests the flow; the redis leg proves the property.
    prefix = f"t{uuid4().hex[:12]}"
    mcp = with_tool(
        QuickMCP(
            "t",
            components=[TasksComponent()],
            environ=store_environ | {"STORE_PREFIX": prefix},
        )
    )
    async with Client(mcp.server) as client:
        assert (await client.call_tool("answer")).data == 42
        async with Store(engine, prefix=prefix) as store:
            await store.put("stream", 1)
            assert await _listed(store) == ["stream"]
            if engine.remote:
                conn = await store._conn()
                own = [k async for k in conn.scan_iter(match=f"{prefix}-tasks:*")]
                assert own, "Docket wrote no keys under its own prefix"
            assert (await client.call_tool("answer")).data == 42
            await store.delete("stream")


def test_without_the_extra_the_component_names_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "fastmcp_tasks", None)
    kubed.mcp.tasks._extension_class.cache_clear()
    try:
        with pytest.raises(ImportError, match=r"kubed-mcp\[tasks\]"):
            TasksComponent()
        monkeypatch.setitem(sys.modules, "docket", None)
        with pytest.raises(ImportError, match=r"kubed-mcp\[tasks\]"):
            kubed.mcp.tasks.Docket  # noqa: B018
    finally:
        monkeypatch.undo()
        kubed.mcp.tasks._extension_class.cache_clear()


class Hub:
    pass


def _tasks_ext(mcp):
    (ext,) = [
        e for e in mcp.server._extensions.values() if isinstance(e, TasksExtension)
    ]
    return ext


async def test_before_drain_ends_a_waiting_task():
    gate, order, running = asyncio.Event(), [], asyncio.Event()

    async def release():
        order.append("before_drain")
        gate.set()

    mcp = QuickMCP("t", components=[TasksComponent(before_drain=[release])], environ={})

    @mcp.tool(task=True)
    async def wait() -> int:
        running.set()
        await asyncio.wait_for(gate.wait(), 5)
        order.append("ended")
        return 1

    with anyio.fail_after(5):
        async with (
            asgi_server(mcp.server) as running_server,
            Client(running_server.transport()) as client,
        ):
            await call_tool_task(client, "wait")
            await running.wait()
    assert order == ["before_drain", "ended"]


async def test_a_raising_before_drain_is_logged_and_the_next_runs(caplog):
    caplog.set_level(logging.ERROR, logger="kubed.mcp.tasks")
    ran = []

    async def boom():
        raise RuntimeError("secret-detail")

    async def ok():
        ran.append(1)

    mcp = with_tool(
        QuickMCP("t", components=[TasksComponent(before_drain=[boom, ok])], environ={})
    )
    async with Client(mcp.server):
        pass
    assert ran == [1]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].getMessage().endswith("boom raised RuntimeError")
    assert "tasks: before_drain" in errors[0].getMessage()
    assert "secret-detail" not in caplog.text


async def test_a_before_drain_fn_takes_an_injected_singleton():
    seen = []
    hub = Hub()

    async def stop_hub(hub: Inject[Hub]):
        seen.append(hub)

    mcp = QuickMCP(
        "t", components=[TasksComponent(before_drain=[stop_hub])], environ={}
    )
    mcp.singleton(Hub, lambda: hub)
    async with Client(mcp.server):
        assert seen == []
    assert seen == [hub]


async def test_docket_starts_after_the_components_and_stops_before_them():  # TSK-2
    order = []

    class Recorder(Component):
        async def start(self, section):
            order.append("start")

        async def stop(self):
            order.append("stop")

    async def drain():
        order.append("before_drain")

    mcp = with_tool(
        QuickMCP(
            "t",
            components=[Recorder(), TasksComponent(before_drain=[drain])],
            environ={},
        )
    )
    async with Client(mcp.server):
        pass
    assert order == ["start", "before_drain", "stop"]


async def test_a_tool_takes_the_servers_docket():  # QUE-2
    done = asyncio.Event()
    mcp = with_tool(QuickMCP("t", components=[TasksComponent()], environ={}))

    async def work():
        done.set()

    @mcp.tool
    async def enqueue(docket: Inject[Docket]) -> bool:
        assert docket is mcp.server._docket
        await docket.add(work, key="k")()
        return True

    async with Client(mcp.server) as client:
        docket = mcp.server._docket
        docket.register(work)
        assert (await client.call_tool("enqueue")).data is True
        with anyio.fail_after(5):
            await done.wait()


async def test_docket_does_not_resolve_before_serving():
    mcp = with_tool(QuickMCP("t", components=[TasksComponent()], environ={}))
    with pytest.raises(LookupError, match="only while the server serves"):
        await mcp._container.resolve(Docket)
    async with Client(mcp.server):
        assert await mcp._container.resolve(Docket) is mcp.server._docket
    with pytest.raises(LookupError, match="only while the server serves"):
        await mcp._container.resolve(Docket)


async def test_with_no_task_tool_docket_says_why():
    mcp = QuickMCP("t", components=[TasksComponent()], environ={})

    @mcp.tool
    async def ask() -> str:
        await lookup(Docket)()
        return "x"

    async with Client(mcp.server) as client:
        with pytest.raises(Exception, match="no task=True tool"):
            await client.call_tool("ask")


async def test_without_the_component_docket_names_it():
    mcp = QuickMCP("t", environ={})
    with pytest.raises(
        LookupError, match=r"pass kubed.mcp.tasks.TasksComponent\(\) in components="
    ):
        await mcp._container.resolve(Docket)


def test_clone_keeps_the_container_and_before_drain_by_reference():
    class Owner:
        async def stop(self):
            pass

    owner = Owner()
    mcp = QuickMCP(
        "t", components=[TasksComponent(before_drain=[owner.stop])], environ={}
    )
    ext = _tasks_ext(mcp)
    copy_ = ext.clone()
    assert copy_ is not ext
    assert copy_._container is ext._container
    assert all(
        a is b for a, b in zip(copy_._before_drain, ext._before_drain, strict=True)
    )
    assert copy_._before_drain[0].__self__ is owner


async def test_a_session_dependency_is_refused_before_the_drain(caplog):
    caplog.set_level(logging.ERROR, logger="kubed.mcp.tasks")
    ran = []

    async def wants_session(hub: Inject[Hub]):
        ran.append("never")

    async def ok():
        ran.append("ok")

    mcp = QuickMCP(
        "t",
        components=[TasksComponent(before_drain=[wants_session, ok])],
        environ={},
    )
    mcp.session(Hub, lambda: Hub(), by=str, ttl=60)
    async with Client(mcp.server):
        pass
    assert ran == ["ok"]
    assert "wants_session raised LookupError" in caplog.text


# --- work (TSK-9, QUE-3) ---

DONE: dict[str, asyncio.Event] = {}
ticks: list[float] = []


EVERY_100MS = Perpetual(every=timedelta(milliseconds=100), automatic=True)
NEVER = Perpetual()


async def tick(perpetual: Perpetual = EVERY_100MS) -> None:
    ticks.append(time.monotonic())


async def once(done: str) -> None:
    DONE[done].set()


@pytest.mark.parametrize("task_tool", [True, False])
async def test_an_automatic_perpetual_in_work_runs_from_the_start(task_tool):
    ticks.clear()
    mcp = QuickMCP("t", components=[TasksComponent(work=[tick])], environ={})
    if task_tool:
        with_tool(mcp)
    with anyio.fail_after(10):
        async with Client(mcp.server):
            while len(ticks) < 2:
                await asyncio.sleep(0.05)
    assert len(ticks) >= 2


async def test_work_alone_starts_a_docket():  # QUE-3
    seen = []
    mcp = QuickMCP("t", components=[TasksComponent(work=[once])], environ={})

    @mcp.tool
    async def probe() -> bool:
        seen.append(await lookup(Docket)() is mcp.server._docket)
        return True

    with anyio.fail_after(10):
        async with Client(mcp.server) as client:
            assert mcp.server._docket is not None
            assert mcp.server._worker is not None
            await client.call_tool("probe")
        assert seen == [True]
        assert mcp.server._docket is None
        assert mcp.server._worker is None


async def test_work_is_known_by_name():
    DONE["a"] = asyncio.Event()
    mcp = with_tool(QuickMCP("t", components=[TasksComponent(work=[once])], environ={}))

    @mcp.tool
    async def enqueue(docket: Inject[Docket]) -> bool:
        await docket.add("once")(done="a")
        return True

    with anyio.fail_after(10):
        async with Client(mcp.server) as client:
            await client.call_tool("enqueue")
            await asyncio.wait_for(DONE["a"].wait(), 5)


async def test_work_docket_refuses_fails_the_boot():
    async def two(a: Perpetual = NEVER, b: Perpetual = NEVER) -> None:  # two Perpetuals
        pass

    for tool in (True, False):
        mcp = QuickMCP("t", components=[TasksComponent(work=[two])], environ={})
        if tool:
            with_tool(mcp)
        with pytest.raises(Exception, match="Perpetual"):
            with anyio.fail_after(10):
                async with Client(mcp.server):
                    pass


def test_work_that_is_not_callable_is_a_type_error():
    with pytest.raises(TypeError, match="work= takes callables"):
        TasksComponent(work=[3])


async def test_the_own_worker_turns_at_the_check_interval():
    mcp = QuickMCP(
        "t",
        components=[TasksComponent(work=[once], check_interval=0.2)],
        environ={},
    )
    async with Client(mcp.server):
        worker = mcp.server._worker
        assert (
            worker.minimum_check_interval
            == worker.scheduling_resolution
            == timedelta(seconds=0.2)
        )


@pytest.mark.parametrize("task_tool", [True, False])
async def test_a_work_fn_takes_the_servers_singleton(task_tool):
    hub = Hub()
    got: list[object] = []
    DONE["turn"] = asyncio.Event()

    async def turn(n: int, hub: Inject[Hub]) -> None:
        got.append((n, hub))
        DONE["turn"].set()

    mcp = QuickMCP("t", components=[TasksComponent(work=[turn])], environ={})
    mcp.singleton(Hub, lambda: hub)
    if task_tool:
        with_tool(mcp)

    @mcp.tool
    async def enqueue(docket: Inject[Docket]) -> bool:
        await docket.add(turn)(n=3)
        return True

    with anyio.fail_after(10):
        async with Client(mcp.server) as client:
            await client.call_tool("enqueue")
            await asyncio.wait_for(DONE["turn"].wait(), 5)
    assert got == [(3, hub)]


async def test_a_work_fn_asking_for_a_transient_fails(caplog):
    caplog.set_level(logging.ERROR)
    DONE["bad"] = asyncio.Event()
    ran = []

    async def bad(hub: Inject[Hub]) -> None:
        ran.append(hub)

    async def good() -> None:
        DONE["bad"].set()

    mcp = QuickMCP("t", components=[TasksComponent(work=[bad, good])], environ={})
    mcp.transient(Hub, lambda: Hub())

    @mcp.tool
    async def enqueue(docket: Inject[Docket]) -> bool:
        await docket.add(bad)()
        await docket.add(good)()
        return True

    with anyio.fail_after(10):
        async with Client(mcp.server) as client:
            await client.call_tool("enqueue")
            await asyncio.wait_for(DONE["bad"].wait(), 5)
            await asyncio.sleep(0.2)
    assert ran == []
    assert "is a transient: mcp.resolve() outside a call" in caplog.text


# --- carry (TSK-6) ---


def who_of_request(request):
    return {"X-Who": request.query_params["who"], "x-pin": None}


def carried_tool(mcp):
    @mcp.tool(task=True)
    async def who() -> dict:
        headers = (request_values() or ({}, {}))[1]
        return {"who": headers.get("x-who"), "pin": headers.get("x-pin")}

    @mcp.tool
    async def plain() -> dict:
        return {"who": request_values()[1].get("x-who")}

    return mcp


async def test_a_worker_reads_what_carry_resolved():
    mcp = carried_tool(
        QuickMCP("t", components=[TasksComponent(carry=who_of_request)], environ={})
    )
    with anyio.fail_after(20):
        async with over_http(mcp, params={"who": "ann"}) as client:
            task = await call_tool_task(client, "who")
            assert (await task.result()).data == {"who": ["ann"], "pin": None}


async def test_a_client_cannot_send_a_carried_value():  # Review Focus 5
    mcp = carried_tool(
        QuickMCP("t", components=[TasksComponent(carry=who_of_request)], environ={})
    )
    with anyio.fail_after(20):
        async with over_http(
            mcp,
            params={"who": "ann"},
            headers={"X-Who": "mallory", "X-Pin": "evil"},
        ) as client:
            task = await call_tool_task(client, "who")
            assert (await task.result()).data == {"who": ["ann"], "pin": None}


async def test_carry_runs_for_every_tool_call_over_http():
    mcp = carried_tool(
        QuickMCP("t", components=[TasksComponent(carry=who_of_request)], environ={})
    )
    with anyio.fail_after(20):
        async with over_http(mcp, params={"who": "bob"}) as client:
            assert (await client.call_tool("plain")).data == {"who": ["bob"]}


async def test_off_http_carry_is_not_called():
    calls = []

    def carry(request):
        calls.append(request)
        return {}

    mcp = carried_tool(
        QuickMCP("t", components=[TasksComponent(carry=carry)], environ={})
    )
    with anyio.fail_after(20):
        async with Client(mcp.server) as client:
            task = await call_tool_task(client, "who")
            await task.result()
    assert calls == []


def boom(request):
    raise ValueError("secret detail")


@pytest.mark.parametrize(
    "carry", [boom, lambda r: {"x-who": "☃"}, lambda r: {"x-who": 3}]
)
async def test_a_failing_carry_fails_the_call_with_internal_error(carry, caplog):
    caplog.set_level(logging.ERROR)
    mcp = carried_tool(
        QuickMCP("t", components=[TasksComponent(carry=carry)], environ={})
    )
    with anyio.fail_after(20):
        async with over_http(mcp) as client:
            with pytest.raises(MCPError) as raised:
                await call_tool_task(client, "who")
    assert raised.value.error.code == INTERNAL_ERROR
    assert "tasks: carry raised" in caplog.text and "for tool 'who'" in caplog.text
    assert "secret detail" not in caplog.text


async def test_a_carry_that_returns_the_sign_in_name_fails_the_call(caplog):  # AUTH-12
    caplog.set_level(logging.ERROR)
    carry = TasksComponent(carry=lambda r: {"X-Kubed-Principal": "x"})
    mcp = carried_tool(QuickMCP("t", components=[carry], environ={}))
    with anyio.fail_after(20):
        async with over_http(mcp) as client:
            with pytest.raises(MCPError) as raised:
                await call_tool_task(client, "who")
    assert raised.value.error.code == INTERNAL_ERROR
    assert raised.value.error.message == "the request's carried values failed"
    (logged,) = [r for r in caplog.records if r.name == "kubed.mcp.tasks"]
    assert logged.levelno == logging.ERROR
    assert logged.getMessage() == "tasks: carry raised ValueError for tool 'who'"


# --- two servers, each worker its own container (DI-15, TSK-9) ---


class Name(str):
    pass


async def test_two_servers_workers_each_see_their_own_container():
    from kubed.mcp import container as container_module

    seen: dict[str, str] = {}
    done = {"a": asyncio.Event(), "b": asyncio.Event()}

    def make(label):
        async def work(name: Inject[Name]) -> None:
            seen[label] = str(name)
            done[label].set()

        work.__name__ = f"work_{label}"
        mcp = QuickMCP(label, components=[TasksComponent(work=[work])], environ={})
        mcp.singleton(Name, lambda: Name(label))

        @mcp.tool
        async def enqueue(docket: Inject[Docket]) -> bool:
            await docket.add(work)()
            return True

        return mcp

    first, second = make("a"), make("b")
    before = container_module.WORKER.get()
    with anyio.fail_after(20):
        async with Client(first.server) as one, Client(second.server) as two:
            await one.call_tool("enqueue")
            await two.call_tool("enqueue")
            await asyncio.wait_for(done["a"].wait(), 5)
            await asyncio.wait_for(done["b"].wait(), 5)
    assert seen == {"a": "a", "b": "b"}
    assert container_module.WORKER.get() is before
    with pytest.raises(RuntimeError):
        await lookup(Name)()


# --- final review ---


class Single:
    pass


class Fresh:
    pass


async def test_resolving_docket_gives_the_reason_outside_serving():  # I1, QUE-3
    holder: dict = {}
    seen: list[str] = []

    class Early(Component):
        async def start(self, section):
            try:
                await holder["mcp"].resolve(Docket)
            except LookupError as error:
                seen.append(str(error))

    mcp = QuickMCP("t", components=[Early(), TasksComponent()], environ={})
    holder["mcp"] = mcp
    async with Client(mcp.server):
        with pytest.raises(LookupError, match="no task=True tool"):
            await mcp.resolve(Docket)
    with pytest.raises(LookupError, match="only while the server serves"):
        await mcp.resolve(Docket)
    assert len(seen) == 1
    assert "only while the server serves" in seen[0]
    assert "transient" not in seen[0]


async def test_resolving_docket_works_while_a_task_tool_serves():
    mcp = with_tool(QuickMCP("t", components=[TasksComponent()], environ={}))
    async with Client(mcp.server):
        assert await mcp.resolve(Docket) is mcp.server._docket


async def test_worker_is_set_only_for_the_worker_not_the_serving_context():
    # I2: run_http_async enters the lifespan in the main task and serves from it.
    ran: list[Single] = []
    done = asyncio.Event()

    async def work(one: Inject[Single]) -> None:
        ran.append(one)
        done.set()

    mcp = QuickMCP("t", components=[TasksComponent(work=[work])], environ={})
    mcp.singleton(Single, Single)

    async def elsewhere():
        return await lookup(Single)()

    with anyio.fail_after(20):
        async with mcp.server._lifespan_manager():
            with pytest.raises(RuntimeError):
                await lookup(Single)()
            with pytest.raises(RuntimeError):
                await asyncio.create_task(elsewhere())
            await mcp.server._docket.add(work)()
            await asyncio.wait_for(done.wait(), 5)
    assert len(ran) == 1


async def test_a_task_tools_inject_resolves_a_singleton_on_the_worker():  # M6
    mcp = QuickMCP("t", components=[TasksComponent()], environ={})
    mcp.singleton(Single, Single)
    mcp.transient(Fresh, Fresh)

    @mcp.tool(task=True)
    async def one(x: Inject[Single]) -> str:
        return type(x).__name__

    @mcp.tool(task=True)
    async def two(x: Inject[Fresh]) -> str:
        return type(x).__name__

    with anyio.fail_after(20):
        async with (
            asgi_server(mcp.server) as running,
            Client(running.transport()) as client,
        ):
            task = await call_tool_task(client, "one")
            assert (await task.result()).data == "Single"
            # a transient has no call to live in on the worker: refused
            bad = await call_tool_task(client, "two")
            with pytest.raises(Exception) as failed:
                await asyncio.wait_for(bad.result(), 5)
            assert "parameter(s): x" in str(failed.value)


async def test_a_middleware_that_built_its_own_request_cannot_spoof_carry():  # I3
    from fastmcp.server.dependencies import get_http_request
    from fastmcp.server.middleware import Middleware
    from starlette.requests import Request

    class Peek(Middleware):
        async def on_call_tool(self, context, call_next):
            r = get_http_request()
            cached = (r.headers, Request(r.scope).headers)  # as a middleware might
            assert cached
            return await call_next(context)

    mcp = carried_tool(
        QuickMCP("t", components=[TasksComponent(carry=who_of_request)], environ={})
    )
    mcp.add_middleware(Peek())
    mcp.server.middleware.insert(0, mcp.server.middleware.pop())
    with anyio.fail_after(20):
        async with over_http(
            mcp,
            params={"who": "ann"},
            headers={"X-Who": "mallory", "X-Pin": "evil"},
        ) as client:
            task = await call_tool_task(client, "who")
            assert (await task.result()).data == {"who": ["ann"], "pin": None}
