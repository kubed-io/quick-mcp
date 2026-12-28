"""Extra files: what a server adds of its own to each plugin's archive (BND-6)."""

from __future__ import annotations

import json
import logging

import pytest
from bundle_server import (
    BEARER,
    MARKETPLACE,
    fetch,
    kit_server,
    members,
    sha256,
)
from fastmcp.exceptions import AuthorizationError
from fastmcp.resources import ResourceContent, ResourceResult
from fastmcp.server.middleware import Middleware
from fastmcp.utilities.tests import asgi_server
from plugin_server import skill, write

from kubed.mcp import QuickMCP
from kubed.mcp.auth import TokenAuth, principal
from kubed.mcp.plugins import Plugin, View
from kubed.mcp.request import get_http_request
from kubed.mcp.resources import Library, collection, item

ZIP = "/plugins/kit/kit.zip"
INTERNAL = {"error": "internal", "detail": None}
FILES = {"skills/a/SKILL.md": skill("a")}
LOGO = b"\x89PNG\x00\xff"
X = ("lib/x.md", "notes://notes/x")


class Notes(Library):
    scheme = "notes"

    @collection("notes")
    def notes(self, caller):
        return []

    @item("notes/{note_id}")
    def note(self, caller, note_id):
        if note_id == "none":
            return None
        if note_id == "boom":
            raise RuntimeError("secret detail")
        if note_id == "members":
            return None if principal() is None else "members only"
        if note_id == "logo":
            return LOGO
        if note_id == "links":
            return "see notes://notes/y"
        if note_id == "who":
            sent = get_http_request().headers.get("authorization")
            return f"asked by {getattr(principal(), 'subject', None)} {sent}"
        return f"note {note_id}"


def pairs(*found):
    return lambda plugin, view: list(found)


def extra_server(tmp_path, *found, **kw) -> QuickMCP:
    """``kit_server`` with ``Notes`` and, when pairs are given, an ``extra_files``
    that returns them."""
    if found:
        kw["extra_files"] = pairs(*found)
    mcp = kit_server(tmp_path, FILES, **kw)
    mcp.add_library(Notes())
    return mcp


def warnings(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "kubed.mcp.bundles" and r.levelno == logging.WARNING
    ]


def errors(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "kubed.mcp.bundles" and r.levelno == logging.ERROR
    ]


async def plain(tmp_path) -> dict[str, bytes]:
    """The members of the archive with no extra files."""
    return members(await fetch(extra_server(tmp_path / "plain"), ZIP))


async def test_an_extra_file_is_in_the_archive(tmp_path):
    mcp = extra_server(tmp_path, X, ("lib/logo.png", "notes://notes/logo"))

    found = members(await fetch(mcp, ZIP))

    assert found == {
        **await plain(tmp_path),
        "lib/x.md": b"note x",
        "lib/logo.png": LOGO,
    }


async def test_it_is_given_the_plugin_and_the_view(tmp_path):
    calls = []

    def fn(plugin, view):
        calls.append((plugin, view))
        return [X]

    mcp = extra_server(tmp_path, extra_files=fn)
    mcp.plugin_view(lambda: View("k", lambda plugin: True))

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        for path in (ZIP, ZIP, MARKETPLACE):
            assert (await http.get(path)).status_code == 200

    [(plugin, view)] = calls
    assert isinstance(plugin, Plugin) and plugin.name == "kit"
    assert isinstance(view, View) and view.key == "k"


async def test_a_marketplace_digests_the_extra_files(tmp_path):
    mcp = extra_server(tmp_path / "extra", X)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        found = await http.get(MARKETPLACE)
        archive = await http.get(ZIP)
    without = await fetch(extra_server(tmp_path / "plain"), MARKETPLACE)

    [listed] = found.json()["plugins"]
    [other] = without.json()["plugins"]
    assert listed["source"]["sha256"] == sha256(archive)
    assert listed["source"]["sha256"] != other["source"]["sha256"]


@pytest.mark.parametrize(
    "path",
    [
        "/x.md",
        "../x.md",
        "a//x.md",
        "a\\x.md",
        "C:x.md",
        "a\nb.md",
        "",
        ".claude-plugin/plugin.json",
        ".claude-plugin/x.json",
        ".Claude-Plugin/plugin.json",
        ".claude-plugin./plugin.json",
        ".claude-plugin /plugin.json",
        "skills/a/SKILL.md.",
        "skills/a/SKILL.md ",
        "lib./x.md",
        pytest.param("lib/\ud800.md", id="lone-surrogate"),
        pytest.param("a/" * 32768 + "x", id="over-65535-bytes"),
        pytest.param("\u00e9" * 32768, id="over-65535-bytes-encoded"),
        pytest.param("lib/" + "x" * 256, id="segment-over-255-bytes"),
        pytest.param("\u00e9" * 128 + "/x.md", id="segment-over-255-bytes-encoded"),
    ],
)
async def test_a_path_the_archive_may_not_hold_is_left_out(tmp_path, caplog, path):
    mcp = extra_server(tmp_path, (path, "notes://notes/x"))

    found = await fetch(mcp, ZIP)

    assert found.status_code == 200
    [logged] = warnings(caplog)
    assert logged == (
        f"bundles: extra file {path!r} of plugin 'kit' is left out: "
        "an archive may not hold that path"
    )
    assert members(found) == await plain(tmp_path)


@pytest.mark.parametrize(
    ("path", "other"),
    [
        ("skills/a/SKILL.md", "skills/a/SKILL.md"),
        ("Skills/A/skill.md", "skills/a/SKILL.md"),
        ("skills/a", "skills/a/SKILL.md"),
        ("skills/a/SKILL.md/x.md", "skills/a/SKILL.md"),
    ],
)
async def test_a_plugin_file_stays(tmp_path, caplog, path, other):
    mcp = extra_server(tmp_path, (path, "notes://notes/x"))

    found = members(await fetch(mcp, ZIP))

    [logged] = warnings(caplog)
    assert logged == (
        f"bundles: extra file {path!r} of plugin 'kit' is left out: "
        f"{other!r} is there already"
    )
    assert found == await plain(tmp_path)


@pytest.mark.parametrize("second", ["lib/x.md", "LIB/X.md", "lib", "Lib/x.md/y.md"])
async def test_the_first_of_two_extra_files_stays(tmp_path, caplog, second):
    mcp = extra_server(tmp_path, X, (second, "notes://notes/y"))

    found = members(await fetch(mcp, ZIP))

    assert found == {**await plain(tmp_path), "lib/x.md": b"note x"}
    [logged] = warnings(caplog)
    assert logged == (
        f"bundles: extra file {second!r} of plugin 'kit' is left out: "
        "'lib/x.md' is there already"
    )


async def test_two_spellings_of_one_name_collide(tmp_path, caplog):
    composed, decomposed = "lib/\u00e9.md", "lib/e\u0301.md"
    mcp = extra_server(
        tmp_path, (composed, "notes://notes/x"), (decomposed, "notes://notes/y")
    )

    found = members(await fetch(mcp, ZIP))

    assert found == {**await plain(tmp_path), composed: b"note x"}
    [logged] = warnings(caplog)
    assert logged == (
        f"bundles: extra file {decomposed!r} of plugin 'kit' is left out: "
        f"{composed!r} is there already"
    )


def add_beta(mcp, tmp_path) -> None:
    """A second plugin of the library ``kit``."""
    root = write(
        tmp_path / "beta",
        {
            ".claude-plugin/plugin.json": json.dumps({"name": "beta"}),
            "skills/b/SKILL.md": skill("b"),
        },
    )
    mcp.add_plugin(root, namespace="kit")


def listed(response):
    return [p["name"] for p in response.json()["plugins"]]


async def test_a_segment_of_255_bytes_is_held(tmp_path):
    path = "lib/" + "x" * 255
    mcp = extra_server(tmp_path, (path, "notes://notes/x"))

    assert members(await fetch(mcp, ZIP))[path] == b"note x"


@pytest.mark.parametrize(
    ("uri", "reason"),
    [
        ("notes://notes/none", "nothing is there for this request"),
        ("notes://nothing", "nothing is there for this request"),
        ("nope://x", "nothing is there for this request"),
        ("skill://alpha/b/SKILL.md", "nothing is there for this request"),
        ("data://refused", "the request may not read it"),
        ("data://two", "it holds 2 contents, not one"),
        ("data://none", "it holds 0 contents, not one"),
    ],
)
async def test_an_address_the_request_is_not_served_is_left_out(
    tmp_path, caplog, uri, reason
):
    mcp = extra_server(tmp_path, ("lib/bad.md", uri), X)
    other = write(
        tmp_path / "alpha",
        {
            ".claude-plugin/plugin.json": json.dumps({"name": "alpha"}),
            "skills/b/SKILL.md": skill("b"),
        },
    )
    mcp.add_plugin(other, namespace="alpha")
    mcp.plugin_view(lambda: View("k", lambda plugin: plugin.name != "alpha"))

    @mcp.server.resource("data://two")
    def two() -> ResourceResult:
        return ResourceResult([ResourceContent("a"), ResourceContent("b")])

    @mcp.server.resource("data://none")
    def none() -> ResourceResult:
        return ResourceResult([])

    @mcp.server.resource("data://refused")
    def refused() -> str:
        return "refused"

    class Refusing(Middleware):
        async def on_read_resource(self, context, call_next):
            if str(context.message.uri) == "data://refused":
                raise AuthorizationError("not for you")
            return await call_next(context)

    mcp.server.add_middleware(Refusing())

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        found = [await http.get(ZIP) for _ in range(2)]
        marketplace = await http.get(MARKETPLACE)

    assert [r.status_code for r in found] == [200] * 2
    assert members(found[0]) == {**await plain(tmp_path), "lib/x.md": b"note x"}
    assert listed(marketplace) == ["kit"]
    assert errors(caplog) == []
    assert warnings(caplog) == [
        "bundles: extra file 'lib/bad.md' of plugin 'kit' is left out: "
        f"{uri} does not read: {reason}"
    ]


@pytest.mark.parametrize("uri", ["notes://notes/members", "data://members"])
async def test_an_opened_route_leaves_out_what_only_the_signed_in_read(
    tmp_path, caplog, uri
):
    mcp = QuickMCP("t", components=[TokenAuth()], environ={"AUTH_TOKEN": "s3cret"})
    root = write(
        tmp_path / "kit",
        {".claude-plugin/plugin.json": json.dumps({"name": "kit"}), **FILES},
    )
    mcp.add_plugin(root, namespace="kit")
    mcp.add_library(Notes())

    @mcp.server.resource("data://members", auth=lambda ctx: ctx.token is not None)
    def guarded() -> str:
        return "members only"

    fn = pairs(("lib/members.md", uri))
    mcp.serve_bundles("/checked", extra_files=fn)
    mcp.serve_bundles("/opened", extra_files=fn, public=True)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        opened = [await http.get("/opened/kit/kit.zip") for _ in range(2)]
        marketplace = await http.get("/opened/kit/.claude-plugin/marketplace.json")
        checked = await http.get("/checked/kit/kit.zip", headers=BEARER)

    assert [r.status_code for r in opened] == [200] * 2
    assert "lib/members.md" not in members(opened[0])
    assert listed(marketplace) == ["kit"]
    assert members(checked)["lib/members.md"] == b"members only"
    assert warnings(caplog) == [
        "bundles: extra file 'lib/members.md' of plugin 'kit' is left out: "
        f"{uri} does not read: nothing is there for this request"
    ]


async def test_a_read_that_raises_fails_the_archive(tmp_path, caplog):
    def fn(plugin, view):
        return [X, ("lib/bad.md", "notes://notes/boom")]

    mcp = extra_server(tmp_path, extra_files=fn)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        failed = [await http.get(ZIP) for _ in range(2)]
        marketplace = await http.get(MARKETPLACE)

    assert [(r.status_code, r.json()) for r in failed] == [(500, INTERNAL)] * 2
    assert listed(marketplace) == []
    assert errors(caplog) == [
        "bundles: archive kit/kit.zip failed: extra file 'lib/bad.md' does not read: "
        "notes://notes/boom: reading it raised MCPError"
    ]


async def test_a_read_that_fails_once_is_tried_again(tmp_path, caplog):
    down = [True]

    def fn(plugin, view):
        found = [("lib/gone.md", "nope://x"), ("lib/x.md", "data://flaky")]
        return found if plugin.name == "kit" else []

    mcp = extra_server(tmp_path, extra_files=fn)
    add_beta(mcp, tmp_path)

    @mcp.server.resource("data://flaky")
    def flaky() -> str:
        if down:
            raise RuntimeError("the store is down")
        return "back"

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        failed = [await http.get(ZIP) for _ in range(3)]
        without = await http.get(MARKETPLACE)
        beta = await http.get("/plugins/kit/beta.zip")
        logged, warned = errors(caplog), warnings(caplog)
        down.clear()
        again = await http.get(ZIP)
        whole = await http.get(MARKETPLACE)

    assert [r.status_code for r in failed] == [500] * 3
    assert listed(without) == ["beta"] and beta.status_code == 200
    assert len(logged) == 1 and "data://flaky" in logged[0]
    assert warned == []
    [warning] = warnings(caplog)
    assert "lib/gone.md" in warning
    assert again.status_code == 200
    assert members(again)["lib/x.md"] == b"back"
    assert listed(whole) == ["kit", "beta"]


async def test_a_new_set_carries_a_changed_extra_file(tmp_path):
    text = ["before"]
    mcp = extra_server(tmp_path, ("lib/x.md", "data://changing"))

    @mcp.server.resource("data://changing")
    def changing() -> str:
        return text[0]

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        first = await http.get(MARKETPLACE)
        text[0] = "after"
        staging = mcp.plugin_set()
        staging.add(tmp_path / "kit", namespace="kit")
        mcp.serve(staging)
        second = await http.get(MARKETPLACE)
        archive = await http.get(ZIP)

    [before], [after] = first.json()["plugins"], second.json()["plugins"]
    assert members(archive)["lib/x.md"] == b"after"
    assert after["source"]["sha256"] == sha256(archive) != before["source"]["sha256"]


@pytest.mark.parametrize(
    "broken",
    [
        RuntimeError("the function broke"),
        ("lib/x.md",),
        ("lib/x.md", b"notes://notes/x"),
        "ab",
    ],
)
async def test_a_function_that_raises_fails_the_archive(tmp_path, caplog, broken):
    failing = [True]

    def fn(plugin, view):
        if not failing:
            return [X]
        if isinstance(broken, Exception):
            raise broken
        return [broken]

    mcp = extra_server(tmp_path, extra_files=fn)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        failed = [await http.get(ZIP) for _ in range(2)]
        logged = errors(caplog)
        listed = await http.get(MARKETPLACE)
        failing.clear()
        again = await http.get(ZIP)

    assert [(r.status_code, r.json()) for r in failed] == [(500, INTERNAL)] * 2
    assert len(logged) == 2 and all("kit/kit.zip" in line for line in logged)
    assert listed.status_code == 200 and listed.json()["plugins"] == []
    assert again.status_code == 200
    assert members(again)["lib/x.md"] == b"note x"


async def test_an_opened_route_reads_extra_files_as_nobody(tmp_path):
    mcp = QuickMCP("t", components=[TokenAuth()], environ={"AUTH_TOKEN": "s3cret"})
    root = write(
        tmp_path / "kit",
        {".claude-plugin/plugin.json": json.dumps({"name": "kit"}), **FILES},
    )
    mcp.add_plugin(root, namespace="kit")
    mcp.add_library(Notes())
    asked = []

    def fn(plugin, view):
        who = getattr(principal(), "subject", None)
        asked.append((who, get_http_request().headers.get("authorization")))
        return [("lib/who.md", "notes://notes/who")]

    mcp.serve_bundles("/checked", extra_files=fn)
    mcp.serve_bundles("/opened", extra_files=fn, public=True)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        checked = await http.get("/checked/kit/kit.zip", headers=BEARER)
        opened = await http.get("/opened/kit/kit.zip", headers=BEARER)

    assert checked.status_code == opened.status_code == 200
    assert asked[0][0] is not None and asked[0][1] == BEARER["Authorization"]
    assert asked[1:] == [(None, None)]
    assert b"s3cret" in members(checked)["lib/who.md"]
    assert members(opened)["lib/who.md"] == b"asked by None None"
    assert b"s3cret" not in b"".join(members(opened).values())


async def test_each_call_has_its_own_extra_files(tmp_path):
    mcp = extra_server(tmp_path)  # serves /plugins with none
    mcp.serve_bundles("/a", extra_files=pairs(X))
    mcp.serve_bundles("/b", extra_files=pairs(("lib/y.md", "notes://notes/y")))
    mcp.serve_bundles("/c")

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        found = {
            path: members(await http.get(f"/{path}/kit/kit.zip")) for path in "abc"
        }

    bare = await plain(tmp_path)
    assert found == {
        "a": {**bare, "lib/x.md": b"note x"},
        "b": {**bare, "lib/y.md": b"note y"},
        "c": bare,
    }


async def test_the_same_view_gives_the_same_bytes(tmp_path):
    linked = ("lib/links.md", "notes://notes/links")
    one, two = (extra_server(tmp_path / n, X, linked) for n in ("one", "two"))

    first, second = await fetch(one, ZIP), await fetch(two, ZIP)
    prefixed = await fetch(one, ZIP, {"X-MCP-Resource-Prefix": "kb+"})

    assert first.content == second.content
    assert members(first)["lib/links.md"] == b"see notes://notes/y"
    assert members(prefixed)["lib/links.md"] == b"see kb+notes://notes/y"
