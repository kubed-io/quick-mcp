"""A library and a server that has added it, for the resource library tests."""

from __future__ import annotations

from kubed.mcp import QuickMCP
from kubed.mcp.resources import Library, NotFound, collection, item, special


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
            raise NotFound(note_id)
        if note_id == "boom":
            raise RuntimeError("secret detail")
        return f"note {note_id}"

    @special("notes/_next")
    def next(self, caller):
        self.calls.append(("next",))
        return "next"


def served(*libraries: Library) -> QuickMCP:
    mcp = QuickMCP("t")
    for library in libraries:
        mcp.add_library(library)
    return mcp
