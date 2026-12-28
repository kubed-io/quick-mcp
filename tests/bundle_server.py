"""Helpers shared by the bundle tests: a server with one plugin, and what its routes answer."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import httpx2 as httpx
from fastmcp.utilities.tests import asgi_server
from plugin_server import write

from kubed.mcp import QuickMCP


async def fetch(
    mcp: QuickMCP, path: str, headers: dict[str, str] | None = None
) -> httpx.Response:
    """``GET path`` of ``mcp``'s HTTP app, in process."""
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        return await http.get(path, headers=headers)


def members(response: httpx.Response) -> dict[str, bytes]:
    """The archive's members, by path."""
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def sha256(response: httpx.Response) -> str:
    return hashlib.sha256(response.content).hexdigest()


def kit_server(tmp_path: Path, files: dict[str, str], **kw: object) -> QuickMCP:
    """Server ``t`` serving the plugin ``kit`` under the namespace ``kit``, with
    ``files`` written into it: its archive is ``/plugins/kit/kit.zip`` and its skills
    ``skill://kit/<name>``. ``kw`` goes to ``serve_bundles``."""
    root = write(
        tmp_path / "kit",
        {
            ".claude-plugin/plugin.json": json.dumps(
                {"name": "kit", "description": "The kit plugin."}
            ),
            **files,
        },
    )
    mcp = QuickMCP("t", config={})
    mcp.add_plugin(root, namespace="kit")
    mcp.serve_bundles(**kw)
    return mcp
