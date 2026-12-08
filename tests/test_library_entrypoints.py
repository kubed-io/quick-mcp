"""Installed libraries: resources.<project>.kubed.io (RES-4, ENT-4, ENT-5)."""

from __future__ import annotations

import sys

import pytest
from entrypoint_dists import dist, fake_modules, installed  # noqa: F401

from kubed.mcp import QuickMCP, load_config
from kubed.mcp.resources import LibraryError

pytestmark = pytest.mark.unit

GROUP = "resources.t.kubed.io"

NOTES = """
    from kubed.mcp.resources import Library, collection

    COUNT = []


    class Notes(Library):
        scheme = "notes"

        def __init__(self):
            COUNT.append(1)

        @collection("notes")
        def notes(self, caller):
            return []
"""


@pytest.fixture(autouse=True)
def _forget(fake_modules):  # noqa: F811
    yield


def _imported(prefix):
    return [m for m in sys.modules if m.startswith(prefix)]


def _notes(tmp_path, monkeypatch, group=GROUP, name="demo-notes", entry="notes"):
    prefix = dist(tmp_path, name, group, {entry: "@lib:Notes"}, lib=NOTES)
    installed(monkeypatch, tmp_path)
    return prefix


def _cls(prefix):
    return sys.modules[f"{prefix}lib"].Notes


def test_an_installed_library_is_registered_at_construction(tmp_path, monkeypatch):
    prefix = _notes(tmp_path, monkeypatch)
    mcp = QuickMCP("t")
    assert mcp.libraries == (_cls(prefix),)
    with pytest.raises(ValueError, match="reserved for library"):
        mcp.resource("notes://x")


async def test_it_is_built_by_the_container_on_its_first_read_not_before(
    tmp_path, monkeypatch
):
    prefix = _notes(tmp_path, monkeypatch)
    mcp = QuickMCP("t")
    count = sys.modules[f"{prefix}lib"].COUNT
    assert count == []
    first = await mcp.resolve(_cls(prefix))
    assert await mcp.resolve(_cls(prefix)) is first
    assert count == [1]
    other = QuickMCP("t")
    assert await other.resolve(_cls(prefix)) is not first
    assert count == [1, 1]


def test_another_servers_libraries_are_not_loaded(tmp_path, monkeypatch):
    _notes(tmp_path, monkeypatch, group="resources.other.kubed.io")
    assert QuickMCP("t").libraries == ()
    assert len(QuickMCP("Other").libraries) == 1
    assert QuickMCP("!!!").libraries == ()


def test_a_server_that_has_none_imports_none(tmp_path, monkeypatch):
    prefix = _notes(tmp_path, monkeypatch, group="resources.other.kubed.io")
    QuickMCP("t")
    assert not _imported(prefix)


def test_the_entry_name_is_the_scheme(tmp_path, monkeypatch):
    _notes(tmp_path, monkeypatch, entry="other")
    with pytest.raises(TypeError) as err:
        QuickMCP("t")
    for part in (GROUP, "other", "demo-notes"):
        assert part in str(err.value)


def test_two_distributions_on_one_scheme_are_a_type_error_naming_both(
    tmp_path, monkeypatch
):
    _notes(tmp_path, monkeypatch, name="demo-one")
    _notes(tmp_path, monkeypatch, name="demo-two")
    with pytest.raises(TypeError) as err:
        QuickMCP("t")
    for part in (GROUP, "notes", "demo-one", "demo-two"):
        assert part in str(err.value)


def test_an_installed_library_and_add_library_on_one_scheme_name_both(
    tmp_path, monkeypatch
):
    prefix = _notes(tmp_path, monkeypatch)
    mcp = QuickMCP("t")
    with pytest.raises(LibraryError) as err:
        mcp.add_library(_cls(prefix)())
    assert "already served by library" in str(err.value)
    assert str(err.value).endswith("(registered by demo-notes)")


def test_a_library_that_fails_to_import_stops_construction(tmp_path, monkeypatch):
    dist(
        tmp_path,
        "demo-bad",
        GROUP,
        {"notes": "@lib:Notes"},
        lib="raise RuntimeError('boom')\n",
    )
    installed(monkeypatch, tmp_path)
    with pytest.raises(ImportError) as err:
        QuickMCP("t")
    for part in (GROUP, "notes", "demo-bad"):
        assert part in str(err.value)
    assert isinstance(err.value.__cause__, RuntimeError)


def test_a_failed_construction_does_not_claim_the_config(tmp_path, monkeypatch):
    dist(
        tmp_path,
        "demo-bad",
        GROUP,
        {"notes": "@lib:Notes"},
        lib="raise RuntimeError('boom')\n",
    )
    installed(monkeypatch, tmp_path)
    loaded = load_config(environ={})
    with pytest.raises(ImportError):
        QuickMCP("t", loaded=loaded)
    for path in tmp_path.glob("*.dist-info"):
        for f in path.iterdir():
            f.unlink()
        path.rmdir()
    import importlib

    importlib.invalidate_caches()
    assert QuickMCP("t", loaded=loaded).libraries == ()


def test_what_is_not_a_library_is_a_type_error(tmp_path, monkeypatch):
    dist(
        tmp_path,
        "demo-no",
        GROUP,
        {"notes": "@lib:Notes"},
        lib="class Notes:\n    scheme = 'notes'\n",
    )
    installed(monkeypatch, tmp_path)
    with pytest.raises(TypeError, match="is not a subclass of Library"):
        QuickMCP("t")


@pytest.mark.parametrize(
    ("scheme", "text"),
    [("skill", "belongs to the plugins"), ("ui", "belongs to MCP Apps")],
)
def test_an_installed_library_with_a_refused_scheme_stops_construction(
    tmp_path, monkeypatch, scheme, text
):
    dist(
        tmp_path,
        "demo-ref",
        GROUP,
        {scheme: "@lib:L"},
        lib=f"""
        from kubed.mcp.resources import Library

        class L(Library):
            scheme = "{scheme}"
        """,
    )
    installed(monkeypatch, tmp_path)
    with pytest.raises(LibraryError, match=f"scheme '{scheme}' {text}"):
        QuickMCP("t")


async def test_a_library_registered_by_the_server_replaces_nothing_it_overrode(
    tmp_path, monkeypatch
):
    prefix = _notes(tmp_path, monkeypatch)
    mcp = QuickMCP("t")
    fake = object.__new__(_cls(prefix))
    mcp.override(_cls(prefix), fake)
    assert await mcp.resolve(_cls(prefix)) is fake
    assert sys.modules[f"{prefix}lib"].COUNT == []
