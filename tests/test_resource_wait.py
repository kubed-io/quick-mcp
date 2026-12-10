"""A read that waits: ``item(..., waits=)``, ``?wait=`` and the library's cap
(RES-16 to RES-21, DLV-20)."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import signal

import mcp_types
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.server.middleware import Middleware
from gateway_server import over_http
from library_server import Jobs, served
from mcp.shared.exceptions import MCPError
from plugin_server import write
from skill_server import read_directory

from kubed.mcp import QuickMCP
from kubed.mcp._wait import until, wait_value
from kubed.mcp.resources import (
    Library,
    LibraryError,
    NotFound,
    collection,
    describe,
    duration,
    item,
    special,
)

pytestmark = pytest.mark.unit


class Short(Jobs):
    wait_cap = 0.5


# ---- RES-16: an item declares that it waits ---------------------------------------


def test_a_waiting_item_names_its_hook_and_the_cap_defaults_to_30():
    shape = describe(Jobs)
    by = {n.attr: n for n in shape.nodes}
    assert by["job"].waits == "settled" and by["current"].waits == "settled_current"
    assert by["log"].waits is None and by["jobs"].waits is None
    assert by["next"].waits is None
    assert shape.wait_cap == 30 == Library.wait_cap


def test_a_library_sets_its_own_cap():
    assert describe(Short).wait_cap == 0.5


@pytest.mark.parametrize("cap", [0, -1, True, "30", float("nan"), float("inf"), None])
def test_a_cap_that_is_not_seconds_above_0_is_refused(cap):
    bad = type("Bad", (Jobs,), {"wait_cap": cap})
    with pytest.raises(
        LibraryError,
        match=r"is not added: wait_cap is a number of seconds above 0, not ",
    ) as caught:
        describe(bad)
    assert str(caught.value).endswith(f"not {cap!r}")


def test_waits_naming_no_method_is_refused():
    class Bad(Library):
        scheme = "jobs"

        @item("jobs/{job_id}", waits="nope")
        def job(self, caller, job_id):
            return None

    with pytest.raises(LibraryError) as caught:
        describe(Bad)
    assert str(caught.value) == (
        f"library {Bad.__module__}.{Bad.__qualname__} is not added: "
        "'jobs/{job_id}' waits on 'nope', which is no method of the library"
    )


def test_waits_naming_an_attribute_that_is_not_a_function_is_refused():
    class Bad(Library):
        scheme = "jobs"
        settled = 3

        @item("jobs/{job_id}", waits="settled")
        def job(self, caller, job_id):
            return None

    with pytest.raises(LibraryError, match="waits on 'settled', which is no method"):
        describe(Bad)


@pytest.mark.parametrize(
    "hook",
    [
        "def settled(self, job_id): ...",
        "def settled(self, caller): ...",
        "def settled(self, caller, other): ...",
    ],
)
def test_a_waits_hook_of_the_wrong_shape_is_refused(hook):
    namespace: dict = {}
    exec(hook, namespace)

    def job(self, caller, job_id):
        return None

    bad = type(
        "Bad",
        (Library,),
        {
            "scheme": "jobs",
            "settled": namespace["settled"],
            "job": item("jobs/{job_id}", waits="settled")(job),
        },
    )
    with pytest.raises(
        LibraryError,
        match=r"'jobs/\{job_id\}' on settled has the variables \['job_id'\] "
        r"and the hook takes ",
    ):
        describe(bad)


def test_collection_and_special_take_no_waits():
    with pytest.raises(TypeError):
        collection("jobs", waits="settled")
    with pytest.raises(TypeError):
        special("jobs/_next", waits="settled")


async def test_a_server_adds_a_waiting_library():
    mcp = QuickMCP("t")
    mcp.add_library(Jobs())
    assert describe(Jobs).nodes


# ---- RES-17: the duration and the query --------------------------------------------


@pytest.mark.parametrize(
    "value, seconds",
    [
        ("30s", 30),
        ("1500ms", 1.5),
        ("2m", 120),
        ("30", 30),
        ("0", 0),
        ("0s", 0),
        ("030s", 30),
        ("9999999999", 9999999999),
    ],
)
def test_a_duration_is_its_seconds(value, seconds):
    assert duration(value) == seconds


@pytest.mark.parametrize(
    "value",
    [
        "",
        "1.5s",
        "-1",
        "+1",
        " 1",
        "1 ",
        "1 s",
        "1h",
        "1S",
        "1MS",
        "s",
        "ms",
        "abc",
        "\u0663s",  # an Arabic-Indic three
        "\uff13s",  # a fullwidth three
        "12345678901",
        "9" * 5000,
        "1s1",
        "0x10",
    ],
)
def test_anything_else_is_no_duration(value):
    assert duration(value) is None


def test_a_library_read_parses_its_wait_with_the_public_duration():  # RES-27
    import kubed.mcp._libraries

    assert kubed.mcp._libraries.duration is duration


@pytest.mark.parametrize(
    "query, value",
    [
        ("wait=30s", "30s"),
        ("wait=", ""),
        ("wait=1s&wait=2m", "1s"),
        ("wait=bad", "bad"),
    ],
)
def test_a_query_of_wait_alone_gives_its_first_value(query, value):
    assert wait_value(query) == value


@pytest.mark.parametrize(
    "query",
    [
        "",
        "wait",
        "x=1",
        "wait=1s&x=1",
        "x=1&wait=1s",
        "wait=1s&",
        "&wait=1s",
        "WAIT=1s",
        "w%61it=1s",
    ],
)
def test_any_other_query_gives_none(query):
    assert wait_value(query) is None


# ---- RES-18 to RES-20: a wait= query on a waiting item is read ---------------------

NO_QUERY = "a library address takes no query"


def miss(uri: str, reason: str | None = None) -> str:
    return f"Resource not found: {uri!r}" + (f": {reason}" if reason else "")


async def missed(client: Client, uri: str) -> mcp_types.ErrorData:
    """The error ``resources/read`` of ``uri`` answers, and the ``read_resource`` tool
    saying the same."""
    with pytest.raises(MCPError) as caught:
        await client.read_resource(uri)
    tool = await client.call_tool("read_resource", {"uri": uri}, raise_on_error=False)
    assert tool.is_error
    assert tool.content[0].text == caught.value.error.message
    return caught.value.error


def warned(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "kubed.mcp.resources" and r.levelno >= logging.WARNING
    ]


async def test_a_wait_on_a_value_that_is_not_waiting_answers_at_once():
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        got = await client.read_resource("jobs://jobs/b?wait=30s")
    assert got[0].text == "job b done see jobs://jobs/b"
    assert jobs.calls == [("settled", "b"), ("job", "b")]


async def test_a_read_without_wait_runs_no_waits_hook():
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        got = await client.read_resource("jobs://jobs/a")
    assert got[0].text == "job a working see jobs://jobs/b"
    assert jobs.calls == [("job", "a")]


async def test_wait_0_is_no_wait_and_runs_no_waits_hook():
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        got = await client.read_resource("jobs://jobs/a?wait=0")
    assert got[0].text == "job a working see jobs://jobs/b"
    assert jobs.calls == [("job", "a")]


@pytest.mark.parametrize("value", ["1.5s", "abc", "", "-1", "x" * 100])
async def test_a_bad_value_is_ignored_once_with_a_warning(value, caplog):
    jobs = Jobs()
    caplog.set_level(logging.WARNING, logger="kubed.mcp.resources")
    # Over a connection that outlives a request: the in-memory client's session id is
    # new on every request, and once is per session (DLV-5).
    async with over_http(served(jobs), mode="legacy") as client:
        for _ in range(2):
            got = await client.read_resource(f"jobs://jobs/a?wait={value}")
            assert got[0].text == "job a working see jobs://jobs/b"
    assert jobs.calls == [("job", "a"), ("job", "a")]
    (record,) = warned(caplog)
    message = record.getMessage()
    assert record.levelno == logging.WARNING
    assert "query parameter wait" in message
    assert repr(value[:64]) in message
    if len(value) > 64:
        assert value[:65] not in message  # cut to 64 characters


@pytest.mark.parametrize(
    "uri",
    [
        "jobs://jobs/a?wait=1s&x=1",
        "jobs://jobs/a?x=1&wait=1s",
        "jobs://jobs/a?wait",
        "jobs://jobs/a?",
        "jobs://jobs/a/log?wait=1s",
        "jobs://jobs/_next?wait=1s",
        "jobs://jobs?wait=1s",
        "jobs://jobs/_index.md?wait=1s",
        "jobs://jobs/_index.json?wait=1s",
    ],
)
async def test_any_other_query_is_still_the_no_query_miss(uri):
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        error = await missed(client, uri)
    assert error.message == miss(uri, NO_QUERY)
    assert error.data == {"uri": uri}
    assert jobs.calls == []


@pytest.mark.parametrize("uri", ["jobs://jobs?wait=1s", "jobs://jobs/a?wait=1s"])
async def test_a_directory_read_with_wait_is_still_no_directory(uri):
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        with pytest.raises(MCPError) as caught:
            await read_directory(client, uri=uri)
    assert caught.value.error.code == -32602
    assert caught.value.error.message == f"Directory not found: {NO_QUERY}"
    assert jobs.calls == []


async def test_a_fragment_after_the_wait_is_no_part_of_it():
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        got = await client.read_resource("jobs://jobs/b?wait=30s#top")
    assert got[0].text == "job b done see jobs://jobs/b"
    assert jobs.calls == [("settled", "b"), ("job", "b")]


@pytest.mark.parametrize("plain", ["jobs://current#x", "jobs://jobs/_next#x"])
async def test_a_query_inside_a_fragment_is_no_query(plain):
    async def read(uri: str) -> tuple[str, str, list[tuple]]:
        jobs = Jobs()
        async with Client(served(jobs).server) as client:
            got = (await client.read_resource(uri))[0].text
            tool = await client.call_tool("read_resource", {"uri": uri})
        return got, tool.content[0].text, jobs.calls

    assert await read(f"{plain}?wait=1s") == await read(plain)


async def test_a_query_inside_the_fragment_of_an_item_with_a_path_variable_is_fastmcps():
    # Pins today's behaviour, a known gap (RES-25): FastMCP re-spells a template read
    # through forward_uri (fastmcp/resources/template.py), which takes the query
    # without dropping the fragment, so the ?wait=1s inside #x becomes a real query.
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource("jobs://jobs/a/log#x?wait=1s")
    assert caught.value.error.message == miss("jobs://jobs/a/log?wait=1s", NO_QUERY)
    assert jobs.calls == []


async def test_a_query_inside_a_folders_fragment_is_no_query():
    async def rows(uri: str) -> tuple[list[str], list[tuple]]:
        jobs = Jobs()
        async with Client(served(jobs).server) as client:
            page = await read_directory(client, uri=uri)
        return [r["uri"] for r in page["resources"]], jobs.calls

    assert await rows("jobs://jobs#x?wait=1s") == await rows("jobs://jobs#x")


async def test_a_repeated_wait_takes_the_first_value():
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        started = asyncio.get_running_loop().time()
        got = await asyncio.wait_for(
            client.read_resource("jobs://jobs/a?wait=100ms&wait=20s"), 5
        )
        took = asyncio.get_running_loop().time() - started
    assert got[0].text == "job a working see jobs://jobs/b"
    assert 0.09 <= took < 2
    assert jobs.calls == [("settled", "a"), ("job", "a")]
    assert jobs.released.is_set()


async def test_a_fixed_waiting_item_takes_wait():
    jobs = Jobs()
    jobs.state["a"] = "done"
    async with Client(served(jobs).server) as client:
        got = await client.read_resource("jobs://current?wait=30s")
    assert got[0].text == "job a done see jobs://jobs/b"
    assert jobs.calls == [("settled_current",), ("current",)]


async def test_wait_on_a_prompt_is_still_the_prompts_own_miss(tmp_path):
    root = write(
        tmp_path / "p",
        {
            ".claude-plugin/plugin.json": json.dumps({"name": "p"}),
            "commands/plain.md": "---\ndescription: Plain.\n---\nNothing to fill.\n",
        },
    )
    mcp = QuickMCP("t", config={})
    mcp.add_plugin(root, namespace="kit")
    mcp.add_library(Jobs())
    uri = "prompt://kit/plain.md?wait=1s"
    async with Client(mcp.server) as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource(uri)
    assert caught.value.error.message == miss(
        uri, "a prompt address takes only ?arguments="
    )


# ---- RES-18, RES-19: the wait ---------------------------------------------------------


async def test_a_wait_answers_when_the_library_says_it_changed():
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        read = asyncio.create_task(client.read_resource("jobs://jobs/a?wait=30s"))
        await asyncio.wait_for(jobs.subscribed.wait(), 5)
        assert not read.done()
        jobs.finish("a")
        got = await asyncio.wait_for(read, 5)
    assert got[0].text == "job a done see jobs://jobs/b"
    assert jobs.released.is_set()
    assert jobs.calls == [("settled", "a"), ("job", "a")]
    assert jobs.callers[0] is jobs.callers[1]  # one caller for both hooks


async def test_a_wait_that_ends_answers_the_value_as_it_is(caplog):
    jobs = Jobs()
    caplog.set_level(logging.DEBUG)
    async with Client(served(jobs).server) as client:
        started = asyncio.get_running_loop().time()
        got = await asyncio.wait_for(
            client.read_resource("jobs://jobs/a?wait=100ms"), 5
        )
        took = asyncio.get_running_loop().time() - started
    assert got[0].text == "job a working see jobs://jobs/b"
    assert 0.09 <= took < 2
    assert jobs.released.is_set()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_a_wait_is_cut_to_the_librarys_cap_without_a_word(caplog):
    jobs = Short()  # wait_cap = 0.5
    caplog.set_level(logging.DEBUG)
    async with Client(served(jobs).server) as client:
        started = asyncio.get_running_loop().time()
        got = await asyncio.wait_for(client.read_resource("jobs://jobs/a?wait=2m"), 5)
        took = asyncio.get_running_loop().time() - started
    assert got[0].text == "job a working see jobs://jobs/b"
    assert 0.45 <= took < 1.5
    assert jobs.released.is_set()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_a_fixed_item_waits_with_a_sync_hook_that_returns_the_coroutine():
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        read = asyncio.create_task(client.read_resource("jobs://current?wait=30s"))
        await asyncio.wait_for(jobs.subscribed.wait(), 5)
        assert not read.done()
        jobs.finish("a")
        got = await asyncio.wait_for(read, 5)
    assert got[0].text == "job a done see jobs://jobs/b"
    assert jobs.calls == [("settled_current",), ("current",)]
    assert jobs.released.is_set()


async def test_a_read_that_finds_nothing_after_the_wait_is_the_plain_miss():
    jobs = Jobs()
    uri = "jobs://jobs/a?wait=30s"
    async with Client(served(jobs).server) as client:
        read = asyncio.create_task(client.read_resource(uri))
        await asyncio.wait_for(jobs.subscribed.wait(), 5)
        jobs.remove("a")
        with pytest.raises(MCPError) as caught:
            await asyncio.wait_for(read, 5)
    assert caught.value.error.message == miss(uri)


class Faulty(Jobs):
    """A waits hook that fails as ``fault`` says."""

    def __init__(self, fault: str) -> None:
        super().__init__()
        self.fault = fault

    async def _failing(self, error: Exception) -> None:
        self.subscribed.set()
        try:
            await asyncio.sleep(0)
            raise error
        finally:
            self.released.set()

    async def settled(self, caller, job_id):
        self._record(caller, "settled", job_id)
        fault = self.fault
        if fault == "notfound":
            raise NotFound("it was removed")
        if fault == "raise":
            raise RuntimeError("secret")
        if fault == "true":
            return True
        if fault == "method":
            return asyncio.Event().wait  # the bound method, not its awaitable
        if fault == "awaited-notfound":
            return self._failing(NotFound("it was removed"))
        return self._failing(RuntimeError("secret"))  # "awaited-raise"


def failed(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "kubed.mcp.resources" and r.levelno >= logging.ERROR
    ]


@pytest.mark.parametrize("fault", ["notfound", "awaited-notfound"])
async def test_a_notfound_from_the_wait_is_the_miss_with_its_reason(fault):
    jobs = Faulty(fault)
    uri = "jobs://jobs/a?wait=1s"
    async with Client(served(jobs).server) as client:
        error = await asyncio.wait_for(missed(client, uri), 5)
    assert error.message == miss(uri, "it was removed")
    assert ("job", "a") not in jobs.calls  # the read hook not run


@pytest.mark.parametrize("fault", ["raise", "true", "method", "awaited-raise"])
async def test_a_wait_that_fails_is_an_internal_error_and_logged(fault, caplog):
    jobs = Faulty(fault)
    caplog.set_level(logging.ERROR, logger="kubed.mcp.resources")
    async with Client(served(jobs).server) as client:
        with pytest.raises(MCPError) as caught:
            await asyncio.wait_for(client.read_resource("jobs://jobs/a?wait=1s"), 5)
    assert caught.value.error.code == -32603
    assert caught.value.error.message == "Internal server error"
    assert "secret" not in repr(caught.value.error)
    (record,) = failed(caplog)
    assert record.exc_info is not None
    assert ("job", "a") not in jobs.calls  # the read hook not run
    if fault == "awaited-raise":
        assert jobs.released.is_set()


def passed_on(hook):
    """A plain decorator: what it wraps is async, the wrapper is not."""

    @functools.wraps(hook)
    def wrapper(*args, **kwargs):
        return hook(*args, **kwargs)

    return wrapper


class Decorated(Jobs):
    """An ``async`` waits hook behind a plain decorator, so it is taken as a sync one
    whose value is the wait, and that wait ends in the real awaitable."""

    @passed_on
    async def settled(self, caller, job_id):
        self._record(caller, "settled", job_id)
        return self._waiting(job_id)


async def test_a_wait_that_ends_in_another_awaitable_is_an_internal_error(caplog):
    jobs = Decorated()
    caplog.set_level(logging.ERROR, logger="kubed.mcp.resources")
    async with Client(served(jobs).server) as client:
        with pytest.raises(MCPError) as caught:
            await asyncio.wait_for(client.read_resource("jobs://jobs/a?wait=30s"), 5)
    assert caught.value.error.code == -32603
    assert caught.value.error.message == "Internal server error"
    (record,) = failed(caplog)
    assert record.exc_info is not None
    assert jobs.calls == [("settled", "a")]  # the read hook not run
    assert not jobs.subscribed.is_set()  # the inner wait never started


# ---- RES-16, RES-21: a Future or Task the library returns is its own ----------------


class Shared(Library):
    """One Future every reader waits on, resolved by the library when the job ends."""

    scheme = "jobs"

    def __init__(self) -> None:
        self.state = "working"
        self.changed: asyncio.Future[None] | None = None

    @item("current", waits="settled")
    def current(self, caller):
        return f"job {self.state}"

    def settled(self, caller):
        if self.state != "working":
            return None
        if self.changed is None:
            self.changed = asyncio.get_running_loop().create_future()
        return self.changed

    def finish(self) -> None:
        self.state = "done"
        assert self.changed is not None
        self.changed.set_result(None)


async def test_a_short_wait_on_a_shared_future_leaves_it_to_the_longer_one():
    jobs = Shared()
    async with Client(served(jobs).server) as client:
        long = asyncio.create_task(client.read_resource("jobs://current?wait=20s"))
        while jobs.changed is None:
            await asyncio.sleep(0.01)
        short = await asyncio.wait_for(
            client.read_resource("jobs://current?wait=100ms"), 5
        )
        assert short[0].text == "job working"
        await asyncio.sleep(0.1)
        assert not jobs.changed.cancelled()
        assert not long.done()  # still waiting
        jobs.finish()  # the library's own write still succeeds
        got = await asyncio.wait_for(long, 5)
    assert got[0].text == "job done"


class OwnTask(Library):
    """The job's own Task is what a reader waits on."""

    scheme = "jobs"

    def __init__(self) -> None:
        self.state = "working"
        self.go = asyncio.Event()
        self.task: asyncio.Task[None] | None = None

    @item("current", waits="settled")
    def current(self, caller):
        return f"job {self.state}"

    def settled(self, caller):
        if self.state != "working":
            return None
        if self.task is None:
            self.task = asyncio.ensure_future(self.work())
        return self.task

    async def work(self) -> None:
        await self.go.wait()
        self.state = "done"


async def test_a_wait_on_the_jobs_own_task_leaves_it_running():
    jobs = OwnTask()
    async with Client(served(jobs).server) as client:
        got = await asyncio.wait_for(
            client.read_resource("jobs://current?wait=100ms"), 5
        )
        assert got[0].text == "job working"
        assert jobs.task is not None
        await asyncio.sleep(0.05)
        assert not jobs.task.done()  # neither cancelled nor ended
        jobs.go.set()
        await asyncio.wait_for(jobs.task, 5)
        got = await client.read_resource("jobs://current")
    assert got[0].text == "job done"


class AwaitsItself(Library):
    """An ``async`` waits hook that awaits the change itself, not returning it."""

    scheme = "jobs"

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.changed = asyncio.Event()
        self.released = asyncio.Event()

    @item("current", waits="settled")
    def current(self, caller):
        return "job working"

    async def settled(self, caller):
        self.started.set()
        try:
            await self.changed.wait()
        finally:
            self.released.set()


class AwaitsItselfShort(AwaitsItself):
    wait_cap = 0.5


async def test_an_async_hook_that_awaits_the_change_is_cut_to_the_cap():
    jobs = AwaitsItselfShort()
    async with Client(served(jobs).server) as client:
        started = asyncio.get_running_loop().time()
        got = await asyncio.wait_for(client.read_resource("jobs://current?wait=2m"), 5)
        took = asyncio.get_running_loop().time() - started
    assert got[0].text == "job working"
    assert 0.45 <= took < 1.5
    assert jobs.released.is_set()


async def test_an_async_hook_that_awaits_the_change_ends_at_the_stop():
    jobs = AwaitsItself()
    mcp = served(jobs)
    async with Client(mcp.server) as client:
        read = asyncio.create_task(client.read_resource("jobs://current?wait=30s"))
        await asyncio.wait_for(jobs.started.wait(), 5)
        mcp._stop.record()
        got = await asyncio.wait_for(read, 2)
    assert got[0].text == "job working"
    assert jobs.released.is_set()


# ---- until(): the race, in-process --------------------------------------------------


async def test_until_returns_when_the_awaitable_ends():
    done = asyncio.Event()
    done.set()
    await asyncio.wait_for(until(done.wait(), 30, None), 2)


async def test_until_returns_at_the_end_of_the_wait_and_releases_the_awaitable():
    jobs = Jobs()
    await asyncio.wait_for(until(jobs._held(asyncio.Event()), 0.05, None), 2)
    assert jobs.subscribed.is_set() and jobs.released.is_set()


async def test_until_returns_on_the_stop_and_releases_the_awaitable():
    jobs = Jobs()
    stop = asyncio.Event()
    waiting = asyncio.create_task(until(jobs._held(asyncio.Event()), 30, stop))
    await asyncio.wait_for(jobs.subscribed.wait(), 2)
    stop.set()
    await asyncio.wait_for(waiting, 2)
    assert jobs.released.is_set()


async def test_until_cancelled_releases_the_awaitable_before_it_ends():
    jobs = Jobs()
    waiting = asyncio.create_task(until(jobs._held(asyncio.Event()), 30, None))
    await asyncio.wait_for(jobs.subscribed.wait(), 2)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert jobs.released.is_set()  # already, not later


async def test_until_raises_what_the_awaitable_raised():
    async def failing() -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await asyncio.wait_for(until(failing(), 30, None), 2)


# ---- RES-21: a cancelled read stops waiting -------------------------------------------


async def test_a_cancelled_read_releases_the_librarys_wait():
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        read = asyncio.create_task(client.read_resource("jobs://jobs/a?wait=30s"))
        await asyncio.wait_for(jobs.subscribed.wait(), 5)
        read.cancel()
        await asyncio.wait_for(jobs.released.wait(), 5)
        # the session still serves
        got = await client.read_resource("jobs://jobs/b")
        assert got[0].text == "job b done see jobs://jobs/b"
    assert ("job", "a") not in jobs.calls


async def test_a_cancelled_read_resource_call_releases_it_too():
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        call = asyncio.create_task(
            client.call_tool("read_resource", {"uri": "jobs://jobs/a?wait=30s"})
        )
        await asyncio.wait_for(jobs.subscribed.wait(), 5)
        call.cancel()
        await asyncio.wait_for(jobs.released.wait(), 5)
        got = await client.read_resource("jobs://jobs/b")
        assert got[0].text == "job b done see jobs://jobs/b"
    assert ("job", "a") not in jobs.calls


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_a_cancelled_read_over_http_releases_it(mode):
    jobs = Jobs()
    async with over_http(served(jobs), mode=mode) as client:
        read = asyncio.create_task(client.read_resource("jobs://jobs/a?wait=30s"))
        await asyncio.wait_for(jobs.subscribed.wait(), 5)
        read.cancel()
        await asyncio.wait_for(jobs.released.wait(), 5)
        got = await client.read_resource("jobs://jobs/b")
        assert got[0].text == "job b done see jobs://jobs/b"
    assert ("job", "a") not in jobs.calls


class Ended(Middleware):
    """Notes whether the library's ``finally`` had run when a read ended."""

    def __init__(self, jobs: Jobs) -> None:
        self.jobs = jobs
        self.released: list[bool] = []
        self.ended = asyncio.Event()

    async def on_read_resource(self, context, call_next):
        try:
            return await call_next(context)
        finally:
            self.released.append(self.jobs.released.is_set())
            self.ended.set()


@pytest.mark.parametrize("over", ["memory", "auto", "legacy"])
async def test_a_cancelled_read_ends_after_the_librarys_finally_has_run(over):
    jobs = Jobs()
    mcp = served(jobs)
    ended = Ended(jobs)
    mcp.add_middleware(ended)
    opened = Client(mcp.server) if over == "memory" else over_http(mcp, mode=over)
    async with opened as client:
        read = asyncio.create_task(client.read_resource("jobs://jobs/a?wait=30s"))
        await asyncio.wait_for(jobs.subscribed.wait(), 5)
        read.cancel()  # the SDK cancels the request's anyio scope
        await asyncio.wait_for(ended.ended.wait(), 5)
    assert ended.released == [True]


# ---- RES-21: a server that stops answers every wait -----------------------------------


async def test_a_stop_answers_a_waiting_read_with_the_value_as_it_is():
    jobs = Jobs()
    mcp = served(jobs)
    async with Client(mcp.server) as client:
        read = asyncio.create_task(client.read_resource("jobs://jobs/a?wait=30s"))
        await asyncio.wait_for(jobs.subscribed.wait(), 5)
        assert not read.done()
        mcp._stop.record()
        got = await asyncio.wait_for(read, 5)
    assert got[0].text == "job a working see jobs://jobs/b"
    assert jobs.released.is_set()


async def test_a_wait_asked_after_the_stop_answers_at_once():
    jobs = Jobs()
    mcp = served(jobs)
    mcp._stop.record()
    async with Client(mcp.server) as client:
        got = await asyncio.wait_for(client.read_resource("jobs://jobs/a?wait=30s"), 2)
    assert got[0].text == "job a working see jobs://jobs/b"
    assert jobs.calls == [("job", "a")]  # no waits hook, no wait


def test_the_server_and_its_libraries_share_one_stop():
    from kubed.mcp._libraries import _LIBRARIES

    mcp = served(Jobs())
    assert _LIBRARIES[mcp.server]._stop is mcp._stop


class Held(Library):
    """An item whose wait lasts until the read ends; ``started`` is set as it begins,
    one event per loop, made by the test."""

    scheme = "held"

    def __init__(self) -> None:
        self.started: asyncio.Event | None = None

    @item("it", waits="hold")
    def it(self, caller):
        return "held"

    async def _hold(self) -> None:
        assert self.started is not None
        self.started.set()
        await asyncio.Event().wait()

    def hold(self, caller):
        return self._hold()


async def _timed(client: Client, uri: str) -> float:
    loop = asyncio.get_running_loop()
    started = loop.time()
    got = await asyncio.wait_for(client.read_resource(uri), 5)
    assert got[0].text == "held"
    return loop.time() - started


async def _stopped_by(client: Client, held: Held, stop) -> float:
    """How long a ``?wait=30s`` read takes when ``stop()`` is called once it holds."""
    held.started = asyncio.Event()
    read = asyncio.create_task(_timed(client, "held://it?wait=30s"))
    await asyncio.wait_for(held.started.wait(), 5)
    stop()
    return await read


def test_a_wait_in_a_second_event_loop_waits_and_a_stop_still_stops():
    held = Held()
    mcp = served(held)

    async def full() -> float:
        held.started = asyncio.Event()
        async with Client(mcp.server) as client:
            return await _timed(client, "held://it?wait=300ms")

    async def stopped() -> float:
        async with Client(mcp.server) as client:
            return await _stopped_by(client, held, mcp._stop.record)

    assert 0.29 <= asyncio.run(full()) < 2
    assert 0.29 <= asyncio.run(full()) < 2  # a second loop waits its full time
    assert asyncio.run(stopped()) < 2  # and its stop still stops
    mcp._stop.record()  # its loop closed: nothing to wake, and no error


def test_a_second_run_waits_again_and_its_stop_still_stops(monkeypatch, root_logging):
    monkeypatch.setattr(uvicorn.Server, "handle_exit", lambda self, sig, frame: None)
    held = Held()
    mcp = QuickMCP("t", environ={"TRANSPORT": "http"})
    mcp.add_library(held)
    runs: list[tuple[float, float]] = []

    def signal_stop() -> None:  # what uvicorn's SIGTERM handler calls
        uvicorn.Server.handle_exit(object.__new__(uvicorn.Server), signal.SIGTERM, None)

    def serve(self, **kwargs) -> None:
        async def once() -> tuple[float, float]:
            held.started = asyncio.Event()
            async with Client(self) as client:
                full = await _timed(client, "held://it?wait=300ms")
                return full, await _stopped_by(client, held, signal_stop)

        runs.append(asyncio.run(once()))

    monkeypatch.setattr("fastmcp.FastMCP.run", serve)
    mcp.run()
    mcp.run()
    for full, stopped in runs:
        assert 0.29 <= full < 2  # a run starts unstopped
        assert stopped < 2


# ---- RES-17: {?wait} where a waiting item's template is written -----------------------

WAITING = "jobs://jobs/{job_id}{?wait}"
CURRENT = "jobs://current{?wait}"
LOG = "jobs://jobs/{job_id}/log"


async def complete(client: Client, uri: str, name: str) -> mcp_types.Completion:
    ref = mcp_types.ResourceTemplateReference(type="ref/resource", uri=uri)
    return await client.complete(ref, {"name": name, "value": ""})


async def test_a_waiting_items_template_is_listed_with_wait():
    async with Client(served(Jobs()).server) as client:
        templates = [t.uri_template for t in await client.list_resource_templates()]
        rows = [str(r.uri) for r in await client.list_resources()]
    assert templates == [WAITING, CURRENT, LOG]
    assert "jobs://current" in rows  # a fixed waiting item keeps its row (Q1)
    assert not [r for r in rows if "{" in r]


async def test_a_waiting_items_template_row_keeps_its_name():
    async with Client(served(Jobs()).server) as client:
        listed = {t.uri_template: t for t in await client.list_resource_templates()}
    assert listed[WAITING].name == "job"
    assert listed[CURRENT].name == "current"


async def test_the_index_spells_the_template_as_the_listing_does():
    async with Client(served(Jobs()).server) as client:
        md = (await client.read_resource("jobs://jobs/_index.md"))[0].text
        page = await read_directory(client, uri="jobs://jobs")
    assert md.splitlines() == [
        "jobs://jobs/a: ",
        "jobs://jobs/b: ",
        "jobs://jobs/_next: ",
        f"{WAITING}: ",
        f"{LOG}: ",
    ]
    assert not [r for r in page["resources"] if "{" in r["uri"]]


async def test_a_fixed_waiting_member_is_its_row_and_its_template_in_the_index():
    class Desk(Jobs):
        @collection("desk")
        def desk(self, caller):
            return []

        @item("desk/now", waits="settled_now")
        def now(self, caller):
            return "now"

        def settled_now(self, caller):
            return None

    async with Client(served(Desk()).server) as client:
        md = (await client.read_resource("jobs://desk/_index.md"))[0].text
        page = await read_directory(client, uri="jobs://desk")
    assert [r["uri"] for r in page["resources"]] == ["jobs://desk/now"]
    assert md == "jobs://desk/now: \njobs://desk/now{?wait}: \n"


async def test_completion_answers_the_listed_template_and_gives_nothing_for_wait():
    async with Client(served(Jobs()).server) as client:
        ids = await complete(client, WAITING, "job_id")
        waits = await complete(client, WAITING, "wait")
        fixed = await complete(client, CURRENT, "wait")
        old = await complete(client, "jobs://jobs/{job_id}", "job_id")
    assert ids.values == ["a", "b"]
    assert waits.values == fixed.values == []
    assert old.values == []  # the path alone is no listed template


async def test_the_listing_is_written_with_the_prefix_behind_a_gateway():
    async with over_http(served(Jobs()), header="kb+") as client:
        templates = [t.uri_template for t in await client.list_resource_templates()]
        md = (await client.read_resource("kb+jobs://jobs/_index.md"))[0].text
        ids = await complete(client, f"kb+{WAITING}", "job_id")
    assert templates == [WAITING, CURRENT, LOG]  # unprefixed (RES-14)
    assert f"kb+{WAITING}" in md and f"kb+{LOG}" in md
    assert ids.values == ["a", "b"]


# ---- RES-21, DLV-20: behind a gateway and through read_resource -----------------------


@pytest.mark.parametrize(
    "sent", ["kb+jobs://jobs/a?wait=30s", "jobs://jobs/a?wait=30s"]
)
async def test_a_prefixed_wait_waits_as_the_plain_one_and_its_text_is_prefixed(sent):
    jobs = Jobs()
    async with over_http(served(jobs), header="kb+") as client:
        read = asyncio.create_task(client.read_resource(sent))
        await asyncio.wait_for(jobs.subscribed.wait(), 5)
        assert not read.done()
        jobs.finish("a")
        got = await asyncio.wait_for(read, 5)
    assert got[0].text == "job a done see kb+jobs://jobs/b"
    assert jobs.calls == [("settled", "a"), ("job", "a")]


async def test_read_resource_waits_as_resources_read_does():
    jobs = Jobs()
    async with Client(served(jobs).server) as client:
        call = asyncio.create_task(
            client.call_tool("read_resource", {"uri": "jobs://jobs/a?wait=30s"})
        )
        await asyncio.wait_for(jobs.subscribed.wait(), 5)
        assert not call.done()
        jobs.finish("a")
        got = await asyncio.wait_for(call, 5)
    assert got.content[0].text == "job a done see jobs://jobs/b"
    assert jobs.calls == [("settled", "a"), ("job", "a")]
    assert jobs.released.is_set()


async def test_read_resource_behind_a_gateway_waits_and_prefixes_its_text():
    jobs = Jobs()
    async with over_http(served(jobs), header="kb+") as client:
        call = asyncio.create_task(
            client.call_tool("read_resource", {"uri": "kb+jobs://jobs/a?wait=30s"})
        )
        await asyncio.wait_for(jobs.subscribed.wait(), 5)
        jobs.finish("a")
        got = await asyncio.wait_for(call, 5)
    assert got.content[0].text == "job a done see kb+jobs://jobs/b"


async def test_read_resource_ignores_a_bad_value_once_with_a_warning(caplog):
    jobs = Jobs()
    caplog.set_level(logging.WARNING, logger="kubed.mcp.resources")
    async with over_http(served(jobs), mode="legacy") as client:
        for _ in range(2):
            got = await client.call_tool(
                "read_resource", {"uri": "jobs://jobs/a?wait=7h"}
            )
            assert got.content[0].text == "job a working see jobs://jobs/b"
    assert jobs.calls == [("job", "a"), ("job", "a")]
    (record,) = warned(caplog)
    assert "query parameter wait" in record.getMessage()
    assert repr("7h") in record.getMessage()


async def test_a_prefixed_miss_with_another_query_names_the_address_as_sent():
    jobs = Jobs()
    uri = "kb+jobs://jobs/a?wait=1s&x=1"
    async with over_http(served(jobs), header="kb+") as client:
        error = await missed(client, uri)
    assert error.message == miss(uri, NO_QUERY)
    assert jobs.calls == []
