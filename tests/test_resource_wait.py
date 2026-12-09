"""A read that waits: ``item(..., waits=)``, ``?wait=`` and the library's cap
(RES-16 to RES-21, DLV-20)."""

from __future__ import annotations

import asyncio

import pytest

from kubed.mcp import QuickMCP
from kubed.mcp._wait import duration, wait_value
from kubed.mcp.resources import (
    Caller,
    Entry,
    Library,
    LibraryError,
    collection,
    describe,
    item,
    special,
)

pytestmark = pytest.mark.unit


class Jobs(Library):
    """Jobs that wait while they are working."""

    scheme = "jobs"

    def __init__(self) -> None:
        self.state = {"a": "working", "b": "done"}
        self.changed: dict[str, asyncio.Event] = {}
        self.subscribed = asyncio.Event()  # set when a wait starts holding
        self.released = asyncio.Event()  # set in the held wait's finally
        self.calls: list[tuple] = []
        self.callers: list[Caller] = []

    def _record(self, caller: Caller, *call: str) -> None:
        self.calls.append(call)
        self.callers.append(caller)

    def _text(self, job_id: str) -> str | None:
        state = self.state.get(job_id)
        return None if state is None else f"job {job_id} {state} see jobs://jobs/b"

    def _waiting(self, job_id: str):
        if self.state.get(job_id) != "working":
            return None
        return self._held(self.changed.setdefault(job_id, asyncio.Event()))

    async def _held(self, event: asyncio.Event) -> None:
        self.subscribed.set()
        try:
            await event.wait()
        finally:
            self.released.set()

    @collection("jobs")
    def jobs(self, caller):
        self._record(caller, "jobs")
        return [Entry(f"jobs/{job_id}", job_id) for job_id in self.state]

    @item("jobs/{job_id}", waits="settled")
    def job(self, caller, job_id):
        self._record(caller, "job", job_id)
        return self._text(job_id)

    async def settled(self, caller, job_id):
        self._record(caller, "settled", job_id)
        return self._waiting(job_id)

    @item("current", waits="settled_current")
    def current(self, caller):
        self._record(caller, "current")
        return self._text("a")

    def settled_current(self, caller):
        self._record(caller, "settled_current")
        return self._waiting("a")

    @item("jobs/{job_id}/log")
    def log(self, caller, job_id):
        self._record(caller, "log", job_id)
        return f"log {job_id}"

    @special("jobs/_next")
    def next(self, caller):
        self._record(caller, "next")
        return "next"

    def finish(self, job_id: str) -> None:
        self.state[job_id] = "done"
        self.changed.setdefault(job_id, asyncio.Event()).set()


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
