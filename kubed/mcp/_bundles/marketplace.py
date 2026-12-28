"""A library's ``marketplace.json``, in Claude Code's format (BND-5, BND-8)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..plugins import Plugin
    from .kept import Archive


def entry(plugin: Plugin, archive: Archive, url: str) -> dict[str, Any]:
    """``plugin``'s entry: its archive is at ``url``."""
    found: dict[str, Any] = {"name": plugin.name}
    if plugin.description:
        found["description"] = plugin.description
    # What Claude Code itself takes for an archive with no version.
    found["version"] = archive.sha256[:12]
    found["source"] = {"source": "archive", "url": url, "sha256": archive.sha256}
    return found


def document(
    library: str, owner: Mapping[str, str], entries: list[dict[str, Any]]
) -> dict[str, Any]:
    return {"name": library, "owner": dict(owner), "plugins": entries}
