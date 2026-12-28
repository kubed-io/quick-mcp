"""Helpers shared by the bundle tests: a server with one plugin, and what its routes answer."""

from __future__ import annotations

import hashlib
import io
import json
import time
import zipfile
from pathlib import Path

import httpx2 as httpx
import pytest
from fastmcp.utilities.tests import asgi_server
from plugin_server import skill, write

from kubed.mcp import QuickMCP
from kubed.mcp._bundles import forms
from kubed.mcp.auth import TokenAuth, get_access_token, principal
from kubed.mcp.plugins import View
from kubed.mcp.request import get_http_request

MARKETPLACE = "/plugins/kit/.claude-plugin/marketplace.json"
BEARER = {"Authorization": "Bearer s3cret"}


class Counting:
    """Claude Code's form, counting its calls, slow enough for a second request to
    arrive during one, and raising while ``failing`` is set."""

    def __init__(self, form):
        self.name = form.name
        self.form = form
        self.calls = 0
        self.failing = False

    def members(self, contents):
        self.calls += 1
        time.sleep(0.2)
        if self.failing:
            raise RuntimeError("the form broke")
        return self.form.members(contents)


def counted(monkeypatch: pytest.MonkeyPatch) -> Counting:
    """Puts a ``Counting`` in place of Claude Code's form, and returns it."""
    form = Counting(forms.FORMS[forms.CLAUDE])
    monkeypatch.setitem(forms.FORMS, forms.CLAUDE, form)
    return form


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


def signed_server(tmp_path, *, signed_in: bool = True, **kw) -> tuple[QuickMCP, dict]:
    """``open`` and ``secret`` under ``kit``, a view that admits ``secret`` only to a
    principal, and a rewriter on ``open``'s skill; and what each of them saw."""
    seen: dict[str, list] = {"view": [], "rewriter": []}
    mcp = (
        QuickMCP("t", components=[TokenAuth()], environ={"AUTH_TOKEN": "s3cret"})
        if signed_in
        else QuickMCP("t", config={})
    )
    for name, skill_name in (("open", "o"), ("secret", "s")):
        root = write(
            tmp_path / name,
            {
                ".claude-plugin/plugin.json": json.dumps({"name": name}),
                f"skills/{skill_name}/SKILL.md": skill(skill_name),
            },
        )
        mcp.add_plugin(root, namespace="kit")

    def view() -> View:
        request = get_http_request()
        who = principal() if signed_in else None
        key = who is not None
        seen["view"].append(
            {
                "key": key,
                "authorization": request.headers.get("authorization"),
                "principal": who,
                "token": get_access_token() if signed_in else None,
                "scope": request.headers.get("x-scope"),
            }
        )
        return View(key, lambda plugin: key or plugin.name != "secret")

    def rewriter(site, text: str) -> str:
        if site.path != "skills/o/SKILL.md":
            return text
        pair = (principal(), get_http_request().headers.get("authorization"))
        seen["rewriter"].append(pair)
        return text + f"\nseen: {pair[0]!r} {pair[1]!r}\n"

    mcp.plugin_view(view)
    if signed_in:
        mcp.add_rewriter(rewriter)
    mcp.serve_bundles(**kw)
    return mcp, seen


def telling(tmp_path) -> QuickMCP:
    """``kit`` at a checked route, ``/checked``, and an opened one, ``/opened``, with a
    rewriter that writes who asks into its skill, and no view, so no view key tells
    one caller from another."""
    mcp = QuickMCP("t", components=[TokenAuth()], environ={"AUTH_TOKEN": "s3cret"})
    root = write(
        tmp_path / "kit",
        {
            ".claude-plugin/plugin.json": json.dumps({"name": "kit"}),
            "skills/s/SKILL.md": skill("s"),
        },
    )
    mcp.add_plugin(root, namespace="kit")

    def rewriter(site, text: str) -> str:
        who = getattr(principal(), "subject", None)
        sent = get_http_request().headers.get("authorization")
        return f"{text}\nseen: {who} {sent}\n"

    mcp.add_rewriter(rewriter)
    mcp.serve_bundles("/checked")
    mcp.serve_bundles("/opened", public=True)
    return mcp
