"""Connections: the registry by URL prefix, providers and reads (CON-2 to CON-5,
CON-7 to CON-10, ENT-14)."""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, ClassVar

import pytest
from entrypoint_dists import dist, fake_modules, installed  # noqa: F401
from fastmcp import Client

from kubed.mcp import (
    Config,
    ConfigError,
    Connection,
    Connections,
    Inject,
    QuickMCP,
    load_config,
)
from kubed.mcp._connections import PROVIDERS
from kubed.mcp.store import Store

pytestmark = pytest.mark.unit


class One:
    def read(self, connection: Connection, url: str) -> str:
        return "one"


def server() -> QuickMCP:
    return QuickMCP("t", config={})


def test_the_longest_prefix_wins():
    mcp = server()
    mcp.add_connection("github://", settings="a")
    added = mcp.add_connection("github://org-b/", settings="b")
    assert added == Connection("github://org-b/", "b", None)
    assert mcp.connections.find("github://org-b/repo") is added
    assert mcp.connections.find("github://org-a/repo").settings == "a"
    assert mcp.connections.find("gh://x") is None


def test_case_is_matched_as_con_2_says():
    mcp = server()
    flows = mcp.add_connection("https://flows.example.com/", settings="f")
    org = mcp.add_connection("github://org-b/", settings="b")
    find = mcp.connections.find
    assert find("HTTPS://Flows.Example.com/x") is flows
    assert find("https://flows.example.com.example.net/x") is None
    assert find("https://flows.example.com:8443/x") is None
    assert find("https://u:p@flows.example.com/x") is None
    assert find("GITHUB://org-b/x") is org
    assert find("github://ORG-B/x") is None


def test_the_built_ins_are_always_there():
    find = server().connections.find
    assert find("env://X") == Connection("env://", None, None)
    assert find("file:///t").prefix == "file://"


@pytest.mark.parametrize(
    "prefix, provider, text",
    [
        (
            "user:pw@host/",
            None,
            "***@host/: a connection's prefix starts with a scheme and ://",
        ),
        ("op://vault", None, "op://vault: a connection's prefix ends in /"),
        (
            "GitHub://org-a/",
            None,
            "GitHub://org-a/: a connection is already registered as github://org-a/",
        ),
        (
            "https://user:pw@flows.example.com/",
            None,
            "https://***@flows.example.com/: a connection is already registered as "
            "https://***@flows.example.com/",
        ),
        ("env://", None, "env://: env:// and file:// are kubed-mcp's own connections"),
        (
            "FILE://secrets/",
            None,
            "FILE://secrets/: env:// and file:// are kubed-mcp's own connections",
        ),
        (
            "op://",
            "nope",
            "no provider 'nope' in providers.mcp.kubed.io (installed: none)",
        ),
    ],
)
def test_add_connection_refuses(prefix, provider, text):
    mcp = server()
    mcp.add_connection("github://org-a/", settings="a")
    mcp.add_connection("https://user:pw@flows.example.com/", settings="f")
    with pytest.raises(ValueError) as caught:
        mcp.add_connection(prefix, settings="x", provider=provider)
    assert str(caught.value) == text
    found = mcp.connections.find(f"{prefix}x")
    assert found is None or found.settings != "x"


def test_an_unknown_provider_lists_the_group(tmp_path, monkeypatch, fake_modules):  # noqa: F811
    # A provider installed whose module would fail to import, read afresh (ENT-3).
    prefix = dist(
        tmp_path,
        "demo-broken",
        PROVIDERS.name,
        {"broken": "@broken:Broken"},
        broken="raise RuntimeError('imported')\n",
    )
    installed(monkeypatch, tmp_path)
    monkeypatch.setattr(PROVIDERS, "_points", None)
    with PROVIDERS.add("one", One), pytest.raises(ValueError) as caught:
        server().add_connection("op://", settings=None, provider="nope")
    assert str(caught.value) == (
        "no provider 'nope' in providers.mcp.kubed.io (installed: broken, one)"
    )
    assert f"{prefix}broken" not in sys.modules


async def test_connections_is_injectable():
    mcp = server()

    @mcp.tool
    def same(connections: Inject[Connections]) -> bool:
        return connections is mcp.connections

    async with Client(mcp.server) as client:
        assert (await client.call_tool("same", {})).data is True


async def _served(mcp: QuickMCP) -> tuple[list[str], list[str], list[str]]:
    async with Client(mcp.server) as client:
        return (
            sorted(t.name for t in await client.list_tools()),
            sorted(str(r.uri) for r in await client.list_resources()),
            sorted(t.uri_template for t in await client.list_resource_templates()),
        )


async def test_a_connection_serves_nothing():
    bare = await _served(server())
    mcp = server()
    added = mcp.add_connection("op://", settings={"token": "MARK"})
    mcp.add_connection("https://flows.example.com/", settings="f")
    assert await _served(mcp) == bare
    assert "MARK" not in repr(added)  # nor its repr, which a provider may log


# -- providers and reads


class Vault:
    """A provider that counts its builds and reads, and answers from ``ANSWERS``: a
    text, or an exception to raise. A URL it doesn't hold is a ``KeyError``, which is a
    ``LookupError``."""

    ANSWERS: ClassVar[dict[str, Any]] = {}
    BUILT: ClassVar[list[Vault]] = []
    READS: ClassVar[list[tuple[Connection, str]]] = []

    def __init__(self) -> None:
        Vault.BUILT.append(self)

    def read(self, connection: Connection, url: str) -> str:
        Vault.READS.append((connection, url))
        answer = Vault.ANSWERS[url]
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
def vault():
    """``vault`` in the group, and a server with ``op://`` through it."""
    Vault.ANSWERS.clear()
    Vault.BUILT.clear()
    Vault.READS.clear()
    with PROVIDERS.add("vault", Vault):
        mcp = server()
        mcp.add_connection("op://", settings={"k": 1}, provider="vault")
        yield mcp


def test_a_provider_reads_through_its_connection(vault):
    Vault.ANSWERS["op://v/i/f"] = " text\n"
    assert vault.connections.read("op://v/i/f", rule=None) == " text\n"
    assert [(Connection("op://", {"k": 1}, "vault"), "op://v/i/f")] == Vault.READS


def test_a_provider_is_built_on_first_read_only(vault):
    Vault.ANSWERS["op://x"] = "x"
    assert Vault.BUILT == []
    vault.connections.read("op://x", rule=None)
    vault.connections.read("op://x", rule=None)
    assert len(Vault.BUILT) == 1


class SlowVault(Vault):
    def __init__(self) -> None:
        time.sleep(0.05)
        super().__init__()


def test_two_reads_at_once_build_once(vault):
    Vault.ANSWERS["op://x"] = "x"
    mcp = server()
    with PROVIDERS.add("slow", SlowVault):
        mcp.add_connection("op://", settings=None, provider="slow")
        start = threading.Barrier(8)

        def read() -> None:
            start.wait()
            mcp.connections.read("op://x", rule=None)

        threads = [threading.Thread(target=read) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert len(Vault.BUILT) == 1
    assert len(Vault.READS) == 8


class Configured:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def read(self, connection: Connection, url: str) -> str:
        return "yes" if self.cfg is connection.settings else "no"


class NeedsStore:
    def __init__(self, store: Store) -> None:
        self.store = store

    def read(self, connection: Connection, url: str) -> str:
        return "x"


def test_a_provider_takes_what_it_asks_for():
    mcp = server()
    with PROVIDERS.add("configured", Configured), PROVIDERS.add("store", NeedsStore):
        mcp.add_connection("a://", settings=mcp.config, provider="configured")
        mcp.add_connection("b://", settings=None, provider="store")
        assert mcp.connections.read("a://x", rule=None) == "yes"
        with pytest.raises(ConfigError) as caught:
            mcp.connections.read("b://x", rule=None)
    assert str(caught.value) == (
        "b://x: providers.mcp.kubed.io: 'store' can't be built "
        "(an added implementation): LookupError"
    )


def test_a_provider_that_wont_import_names_its_distribution(
    tmp_path,
    monkeypatch,
    fake_modules,  # noqa: F811
):
    dist(
        tmp_path,
        "demo-broken",
        PROVIDERS.name,
        {"broken": "@broken:Broken"},
        broken="raise RuntimeError('MARK')\n",
    )
    installed(monkeypatch, tmp_path)
    monkeypatch.setattr(PROVIDERS, "_points", None)
    mcp = server()
    mcp.add_connection("op://", settings=None, provider="broken")
    with pytest.raises(ConfigError) as caught:
        mcp.connections.read("op://x", rule=None)
    assert str(caught.value) == (
        "op://x: providers.mcp.kubed.io: 'broken' can't be built "
        "(registered by demo-broken): ImportError"
    )


def _refuse(url: str) -> str:
    return "outside the workspace"


def _raise(url: str) -> str:
    raise RuntimeError("MARK")


def _no_env(url: str) -> str | None:
    return "env is closed" if url.startswith("env://") else None


@pytest.mark.parametrize(
    "url, answer, rule, reason",
    [
        ("gh://x", None, None, "no connection answers values at this URL's prefix"),
        (
            "github://x",
            None,
            None,
            "no connection answers values at this URL's prefix",
        ),
        ("op://v", "text", _refuse, "refused: outside the workspace"),
        ("op://v", "text", _raise, "the rule raised RuntimeError"),
        ("ENV://A", None, _no_env, "refused: env is closed"),
        ("op://v", LookupError("MARK"), None, "nothing found"),
        (
            "op://v",
            PermissionError("MARK"),
            None,
            "the provider 'vault' raised PermissionError",
        ),
        ("op://v", "  ", None, "blank text"),
    ],
)
def test_read_fails_closed(vault, url, answer, rule, reason):
    vault.add_connection("github://", settings={"token": "MARK"})
    if answer is not None:
        Vault.ANSWERS[url] = answer
    with pytest.raises(ConfigError) as caught:
        vault.connections.read(url, rule=rule)
    assert str(caught.value) == f"{url}: {reason}"
    assert "MARK" not in str(caught.value)


def test_the_rule_sees_every_url(vault):
    Vault.ANSWERS["op://a"] = "a"
    seen: list[str] = []

    def rule(url: str) -> None:
        seen.append(url)

    for url in ("op://a", "op://missing", "gh://x"):
        with contextlib.suppress(ConfigError):
            vault.connections.read(url, rule=rule)
    assert seen == ["op://a", "op://missing", "gh://x"]


def test_rule_is_required(vault):
    with pytest.raises(TypeError):
        vault.connections.read("op://x")  # type: ignore[call-arg]


def test_env_and_file_read_the_load(tmp_path, monkeypatch):
    (tmp_path / "rel").write_text("  from the file\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("A", raising=False)
    mcp = QuickMCP("t", loaded=load_config(environ={"A": "a "}))
    monkeypatch.chdir(os.sep)
    read = mcp.connections.read
    assert read("env://A", rule=None) == "a "
    assert read("file://rel", rule=None) == "from the file"
    with pytest.raises(ConfigError) as caught:
        read("env://B", rule=None)
    assert str(caught.value) == "env://B: no env var B"


linux = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="FIFOs and /proc/self/fd are Linux's"
)


def _server_in(tmp_path, monkeypatch) -> QuickMCP:
    """A server whose load ran with ``tmp_path`` as its working directory."""
    monkeypatch.chdir(tmp_path)
    return QuickMCP("t", loaded=load_config(environ={}))


def _fds() -> int:
    """How many descriptors this process has open."""
    return len(list(Path("/proc/self/fd").iterdir()))


@linux
def test_a_fifo_is_refused_at_once(tmp_path, monkeypatch):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    read = _server_in(tmp_path, monkeypatch).connections.read
    before, caught = _fds(), []

    def go():
        with pytest.raises(ConfigError) as error:
            read(f"file://{fifo}", rule=None)
        caught.append(str(error.value))

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive()
    assert caught == [f"file://{fifo}: not a regular file"]
    assert _fds() == before


@linux
@pytest.mark.parametrize("target", ["/dev/null", "{tmp}"])
def test_what_is_not_a_regular_file_is_refused(tmp_path, monkeypatch, target):
    path = target.format(tmp=tmp_path)
    read = _server_in(tmp_path, monkeypatch).connections.read
    before = _fds()
    with pytest.raises(ConfigError) as caught:
        read(f"file://{path}", rule=None)
    assert str(caught.value) == f"file://{path}: not a regular file"
    assert _fds() == before


@pytest.mark.parametrize(
    "name, data, reason",
    [
        ("f", b"\xff\xfe", "no UTF-8 text in file f"),
        ("f", b" \n", "blank text in file f"),
        ("nope", None, "no file nope"),
    ],
)
def test_a_file_read_keeps_the_loads_reasons(tmp_path, monkeypatch, name, data, reason):
    if data is not None:
        (tmp_path / name).write_bytes(data)
    read = _server_in(tmp_path, monkeypatch).connections.read
    with pytest.raises(ConfigError) as caught:
        read(f"file://{name}", rule=None)
    assert str(caught.value) == f"file://{name}: {reason}"


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """``denied/f``, ``ok/dir/f``, ``ok/f`` and a ``link`` the test points, under the
    working directory of a server's load; and that server's read."""
    for name, text in [("denied/f", "DENIED"), ("ok/dir/f", "ok"), ("ok/f", "ok")]:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    return tmp_path, _server_in(tmp_path, monkeypatch).connections.read


def _not_under(root: Path):
    """A rule refusing a URL under ``root``, and the list of every URL it is given."""
    seen: list[str] = []
    prefix = f"file://{root.resolve()}/"

    def rule(url: str) -> str | None:
        seen.append(url)
        return "outside the workspace" if url.startswith(prefix) else None

    return rule, seen


def _only_under(root: Path):
    """A rule refusing a URL not under ``root``, and the list of every URL it is given."""
    seen: list[str] = []
    prefix = f"file://{root.resolve()}/"

    def rule(url: str) -> str | None:
        seen.append(url)
        return None if url.startswith(prefix) else "outside the workspace"

    return rule, seen


def _after(monkeypatch, name: str, when: Path, then) -> None:
    """``os.<name>`` calls ``then()`` after the real call on ``when`` returns."""
    real = getattr(os, name) if name != "realpath" else os.path.realpath

    def wrapped(path, *args, **kwargs):
        result = real(path, *args, **kwargs)
        if os.fspath(path) == os.fspath(when):
            then()
        return result

    if name == "realpath":
        monkeypatch.setattr(os.path, "realpath", wrapped)
    else:
        monkeypatch.setattr(os, name, wrapped)


def _without_proc(monkeypatch) -> None:
    """A system whose open file can't name its path through ``/proc``."""
    real = os.readlink

    def readlink(path, *args, **kwargs):
        if os.fspath(path).startswith("/proc/self/fd/"):
            raise FileNotFoundError(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "readlink", readlink)


@linux
def test_the_rule_sees_the_url_then_the_real_path(tree):
    tmp, read = tree
    (tmp / "link").symlink_to(tmp / "ok/f")
    rule, seen = _not_under(tmp / "denied")
    assert read(f"file://{tmp}/link", rule=rule) == "ok"
    assert seen == [f"file://{tmp}/link", f"file://{(tmp / 'ok/f').resolve()}"]


@linux
def test_dot_dot_is_judged_by_the_real_path(tree):
    tmp, read = tree
    rule, _ = _only_under(tmp / "ok")
    with pytest.raises(ConfigError) as caught:
        read(f"file://{tmp}/ok/../denied/f", rule=rule)
    assert str(caught.value) == (
        f"file://{tmp}/ok/../denied/f: refused: outside the workspace"
    )


@linux
def test_a_url_the_rule_refuses_is_never_opened(tree, monkeypatch):
    tmp, read = tree
    opened: list[str] = []
    real = os.open

    def recording(path, *args, **kwargs):
        opened.append(os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", recording)
    rule, _ = _not_under(tmp / "denied")
    with pytest.raises(ConfigError):
        read(f"file://{tmp}/denied/f", rule=rule)
    assert not [path for path in opened if path.endswith("denied/f")]
    assert read(f"file://{tmp}/ok/f", rule=rule) == "ok"
    assert [path for path in opened if path.endswith("ok/f")]


@linux
def test_two_swaps_after_the_open_are_refused(tree, monkeypatch):
    tmp, read = tree
    link = tmp / "link"
    link.symlink_to(tmp / "denied/f")

    def repoint():
        link.unlink()
        link.symlink_to(tmp / "ok/dir/f")

    def swap_the_folder():
        (tmp / "ok/dir").rename(tmp / "ok/away")
        (tmp / "ok/dir").symlink_to(tmp / "denied")

    _after(monkeypatch, "open", link, repoint)
    _after(monkeypatch, "realpath", link, swap_the_folder)
    rule, _ = _not_under(tmp / "denied")
    before = _fds()
    with pytest.raises(ConfigError) as caught:
        read(f"file://{link}", rule=rule)
    message = str(caught.value)
    assert message == f"file://{link}: refused: outside the workspace"
    assert "DENIED" not in message
    assert str(tmp / "denied") not in message
    assert _fds() == before


@linux
def test_a_file_deleted_after_the_open_is_refused(tree, monkeypatch):
    tmp, read = tree
    _after(monkeypatch, "open", tmp / "ok/f", (tmp / "ok/f").unlink)
    rule, _ = _not_under(tmp / "denied")
    with pytest.raises(ConfigError) as caught:
        read(f"file://{tmp}/ok/f", rule=rule)
    assert str(caught.value) == (
        f"file://{tmp}/ok/f: the file changed while it was opened"
    )


@linux
def test_the_rule_raising_on_the_real_path_fails_closed(tree):
    tmp, read = tree
    (tmp / "link").symlink_to(tmp / "ok/f")
    under_ok = f"file://{(tmp / 'ok').resolve()}/"

    def rule(url: str) -> str | None:
        if url.startswith(under_ok):
            raise RuntimeError("MARK")
        return None

    with pytest.raises(ConfigError) as caught:
        read(f"file://{tmp}/link", rule=rule)
    message = str(caught.value)
    assert message == f"file://{tmp}/link: the rule raised RuntimeError"
    assert "MARK" not in message


@linux
def test_without_proc_the_path_is_checked_again(tree, monkeypatch):
    import fcntl

    tmp, read = tree
    link = tmp / "link"
    _without_proc(monkeypatch)
    monkeypatch.delattr(fcntl, "F_GETPATH", raising=False)
    link.symlink_to(tmp / "ok/f")
    rule, seen = _not_under(tmp / "denied")
    assert read(f"file://{link}", rule=rule) == "ok"
    assert seen[1] == f"file://{(tmp / 'ok/f').resolve()}"

    link.unlink()
    link.symlink_to(tmp / "denied/f")

    def repoint():
        link.unlink()
        link.symlink_to(tmp / "ok/f")

    _after(monkeypatch, "open", link, repoint)
    with pytest.raises(ConfigError) as caught:
        read(f"file://{link}", rule=rule)
    assert str(caught.value) == (f"file://{link}: the file changed while it was opened")


@linux
def test_f_getpath_names_the_file(tree, monkeypatch):
    import fcntl

    tmp, read = tree
    (tmp / "link").symlink_to(tmp / "ok/f")
    named = os.fsencode(tmp / "ok/dir/f")
    real = fcntl.fcntl
    _without_proc(monkeypatch)
    monkeypatch.setattr(fcntl, "F_GETPATH", 50, raising=False)

    def macos(fd, cmd, arg=0):
        if cmd == 50:
            return named.ljust(len(arg), b"\0")
        return real(fd, cmd, arg)

    monkeypatch.setattr(fcntl, "fcntl", macos)
    rule, seen = _not_under(tmp / "denied")
    assert read(f"file://{tmp}/link", rule=rule) == "ok"
    assert seen[1] == f"file://{tmp}/ok/dir/f"

    def failing(fd, cmd, arg=0):
        if cmd == 50:
            raise OSError("no path")
        return real(fd, cmd, arg)

    monkeypatch.setattr(fcntl, "fcntl", failing)
    with pytest.raises(ConfigError) as caught:
        read(f"file://{tmp}/link", rule=rule)
    assert str(caught.value) == (
        f"file://{tmp}/link: the file changed while it was opened"
    )


def test_the_url_is_masked():
    with pytest.raises(ConfigError) as caught:
        server().connections.read("https://user:pw@nowhere.example.com/x", rule=None)
    assert str(caught.value) == (
        "https://***@nowhere.example.com/x: no connection answers values at this "
        "URL's prefix"
    )
