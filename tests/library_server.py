"""A library and a server that has added it, for the resource library tests."""

from __future__ import annotations

import asyncio

from kubed.mcp import QuickMCP
from kubed.mcp.resources import (
    Caller,
    Entry,
    Library,
    NotFound,
    collection,
    item,
    special,
)


class Notes(Library):
    scheme = "notes"

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    @collection("notes")
    def notes(self, caller):
        self.calls.append(("notes",))
        return []

    @item("notes/{note_id}")
    def note(self, caller, note_id):
        self.calls.append(("note", note_id))
        if note_id == "none":
            return None
        if note_id == "lost":
            raise NotFound()
        if note_id == "boom":
            raise RuntimeError("secret detail")
        return f"note {note_id}"

    @special("notes/_next")
    def next(self, caller):
        self.calls.append(("next",))
        return "next"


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
            await asyncio.sleep(0)  # a finally that awaits, as an unsubscribe would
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

    def remove(self, job_id: str) -> None:
        del self.state[job_id]
        self.changed.setdefault(job_id, asyncio.Event()).set()


def served(*libraries: Library) -> QuickMCP:
    mcp = QuickMCP("t")
    for library in libraries:
        mcp.add_library(library)
    return mcp
