"""An archive's address, as the request for its marketplace reached the server (BND-4)."""

from __future__ import annotations

import httpx2 as httpx
import pytest
from bundle_server import MARKETPLACE, counted, fetch, kit_server
from fastmcp.utilities.tests import asgi_server
from plugin_server import skill
from starlette.applications import Starlette
from starlette.routing import Mount

FILES = {"skills/s/SKILL.md": skill("s")}
ZIP = "/plugins/kit/kit.zip"

PROTO = "X-Forwarded-Proto is not http or https"
FORWARDED_HOST = "X-Forwarded-Host is not a host"
HOST = "Host is not a host"
PREFIX = "X-Forwarded-Prefix is not a path"

BAD_HOSTS = [
    "good.example.com@evil.example.com",
    "evil.example.com/x",
    "evil.example.com?x=",
    "evil.example.com#",
    "evil.example.com\\x",
    "a b",
    ":443",
    "a.example.com:x",
    "a.example.com:65536",
]
BAD_PREFIXES = [
    "kb",
    "//evil.example.com",
    "/a/../b",
    "/a/%2E%2e/b",
    "/a?b",
    "/a#b",
    "/a b",
    "/\\evil.example.com",
]


def url_of(response: httpx.Response) -> str:
    [listed] = response.json()["plugins"]
    return listed["source"]["url"]


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        (
            {
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "kb.example.com",
                "X-Forwarded-Prefix": "/kb",
            },
            "https://kb.example.com/kb/plugins/kit/kit.zip",
        ),
        (
            {"Host": "kb.example.com:8443"},
            "http://kb.example.com:8443/plugins/kit/kit.zip",
        ),
        (
            {
                "X-Forwarded-Host": "kb.example.com, inner.example.com",
                "X-Forwarded-Proto": "https, http",
            },
            "https://kb.example.com/plugins/kit/kit.zip",
        ),
        ({"X-Forwarded-Proto": "HTTPS"}, "https://127.0.0.1/plugins/kit/kit.zip"),
        (
            {"X-Forwarded-Host": "[2001:db8::1]:8443"},
            "http://[2001:db8::1]:8443/plugins/kit/kit.zip",
        ),
        (
            {"Host": "kb.example.com:65535"},
            "http://kb.example.com:65535/plugins/kit/kit.zip",
        ),
        ({"X-Forwarded-Prefix": "/"}, "http://127.0.0.1/plugins/kit/kit.zip"),
        ({"X-Forwarded-Prefix": ""}, "http://127.0.0.1/plugins/kit/kit.zip"),
        ({"X-Forwarded-Prefix": "/kb/"}, "http://127.0.0.1/kb/plugins/kit/kit.zip"),
    ],
)
async def test_the_address_follows_the_gateway(tmp_path, headers, expected):
    mcp = kit_server(tmp_path, FILES)

    found = await fetch(mcp, MARKETPLACE, headers)

    assert url_of(found) == expected


@pytest.mark.parametrize(
    ("name", "value", "detail"),
    [("X-Forwarded-Host", value, FORWARDED_HOST) for value in BAD_HOSTS]
    + [("Host", value, HOST) for value in BAD_HOSTS]
    + [("X-Forwarded-Proto", value, PROTO) for value in ("javascript", "ftp")]
    + [("X-Forwarded-Prefix", value, PREFIX) for value in BAD_PREFIXES],
)
async def test_a_header_that_is_no_address_is_refused(tmp_path, name, value, detail):
    mcp = kit_server(tmp_path, FILES)

    found = await fetch(mcp, MARKETPLACE, {name: value})

    assert found.status_code == 400
    assert found.json() == {"error": "bad_request", "detail": detail}
    assert "evil" not in found.text


async def test_one_requests_address_never_reaches_another(tmp_path, monkeypatch):
    counting = counted(monkeypatch)
    mcp = kit_server(tmp_path, FILES)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        theirs = await http.get(
            MARKETPLACE, headers={"X-Forwarded-Host": "evil.example.com"}
        )
        ours = await http.get(MARKETPLACE)

    assert "evil.example.com" in url_of(theirs)
    assert "evil.example.com" not in ours.text
    assert theirs.headers["cache-control"] == "no-store"
    assert ours.headers["cache-control"] == "no-store"
    assert counting.calls == 1


async def test_the_address_is_checked_before_the_library(tmp_path):
    mcp = kit_server(tmp_path, FILES)

    found = await fetch(
        mcp,
        "/plugins/nope/.claude-plugin/marketplace.json",
        {"X-Forwarded-Host": "a b"},
    )

    assert found.status_code == 400


async def test_the_archive_route_reads_no_address(tmp_path):
    mcp = kit_server(tmp_path, FILES)

    found = await fetch(mcp, ZIP, {"X-Forwarded-Host": "a b"})

    assert found.status_code == 200


async def test_the_first_of_two_header_lines_counts(tmp_path):
    mcp = kit_server(tmp_path, FILES)
    lines = [("X-Forwarded-Prefix", "/kb"), ("X-Forwarded-Prefix", "/inner")]

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        found = await http.get(MARKETPLACE, headers=lines)

    assert url_of(found) == f"http://127.0.0.1/kb{ZIP}"


def rooted(app, root):
    """``app`` as a server started with the root path ``root`` calls it: the root
    path in the scope, and in front of the path, as written."""

    async def served(scope, receive, send):
        path = root + scope["path"]
        scope = {**scope, "root_path": root, "path": path, "raw_path": path.encode()}
        await app(scope, receive, send)

    return served


@pytest.mark.parametrize(
    ("server_root", "mount", "headers", "front"),
    [
        ("", "/api", {}, "/api"),
        ("", "/api", {"X-Forwarded-Prefix": "/kb"}, "/kb/api"),
        ("", "/api", {"X-Forwarded-Prefix": "/api"}, "/api/api"),
        ("", "/a b", {}, "/a%20b"),
        ("/kb", "", {}, "/kb"),
        ("/k b", "", {}, "/k%20b"),
        ("kb", "", {}, "/kb"),
        ("kb/", "", {}, "/kb"),
        ("/kb/", "", {}, "/kb"),
        ("/", "", {}, ""),
        ("kb", "/api", {}, "/kb/api"),
        ("kb/", "/api", {}, "/kb/api"),
        ("/kb/", "/api", {}, "/kb/api"),
        ("/", "/api", {}, "/api"),
        ("/kb", "", {"X-Forwarded-Prefix": "/kb"}, "/kb"),
        ("/kb", "", {"X-Forwarded-Prefix": "/edge/kb"}, "/edge/kb"),
        ("/kb", "", {"X-Forwarded-Prefix": "/"}, ""),
        ("/kb", "/api", {}, "/kb/api"),
        ("/kb", "/api", {"X-Forwarded-Prefix": "/kb"}, "/kb/api"),
    ],
)
async def test_the_address_holds_where_the_app_is_served(
    tmp_path, server_root, mount, headers, front
):
    inner = kit_server(tmp_path, FILES).server.http_app()
    app = Starlette(routes=[Mount(mount, app=inner)]) if mount else inner
    transport = httpx.ASGITransport(app=rooted(app, server_root))

    async with (
        inner.router.lifespan_context(inner),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http,
    ):
        found = await http.get(mount + MARKETPLACE, headers=headers)

    assert url_of(found) == f"http://127.0.0.1{front}{ZIP}"
