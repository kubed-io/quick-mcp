import sys

import pytest
from entrypoint_dists import dist, fake_modules, installed  # noqa: F401

from kubed.mcp.entrypoints import Group

pytestmark = pytest.mark.unit

GROUP = "backends.demo.kubed.io"


@pytest.fixture(autouse=True)
def _forget(fake_modules):  # noqa: F811
    yield


class Backend:
    kind = ""


def _imported(prefix):
    return [m for m in sys.modules if m.startswith(prefix)]


def test_constructing_a_group_reads_and_imports_nothing(tmp_path, monkeypatch):  # ENT-2
    prefix = dist(
        tmp_path, "demo-x", GROUP, {"echo": "@echo:Echo"}, echo="raise SystemExit\n"
    )
    installed(monkeypatch, tmp_path)
    Group(GROUP, base=Backend)
    assert not _imported(prefix)


def test_names_are_sorted_and_import_nothing(tmp_path, monkeypatch):  # ENT-3
    prefix = dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"zed": "@m:Z", "alpha": "@m:A"},
        m="raise SystemExit\n",
    )
    installed(monkeypatch, tmp_path)
    assert Group(GROUP).names == ("alpha", "zed")
    assert not _imported(prefix)


def test_the_metadata_is_read_once_per_group(tmp_path, monkeypatch):  # ENT-3
    dist(tmp_path, "demo-x", GROUP, {"a": "@m:A"}, m="class A: ...\n")
    installed(monkeypatch, tmp_path)
    group = Group(GROUP)
    assert group.names == ("a",)
    dist(tmp_path, "demo-y", GROUP, {"b": "@n:B"}, n="class B: ...\n")
    installed(monkeypatch, tmp_path)
    assert group.names == ("a",)  # a new Group would see b
    assert Group(GROUP).names == ("a", "b")


def test_get_imports_one_and_returns_the_class(tmp_path, monkeypatch):  # ENT-4
    prefix_a = dist(tmp_path, "demo-x", GROUP, {"a": "@a:A"}, a="class A: ...\n")
    prefix_b = dist(tmp_path, "demo-y", GROUP, {"b": "@b:B"}, b="class B: ...\n")
    installed(monkeypatch, tmp_path)
    group = Group(GROUP)
    cls = group.get("a")
    assert cls.__name__ == "A"
    assert group.get("a") is cls
    assert _imported(prefix_a) and not _imported(prefix_b)


def test_discover_maps_every_name_in_name_order(tmp_path, monkeypatch):  # ENT-4
    dist(tmp_path, "demo-x", GROUP, {"zed": "@z:Z"}, z="class Z: ...\n")
    dist(tmp_path, "demo-y", GROUP, {"alpha": "@a:A"}, a="class A: ...\n")
    installed(monkeypatch, tmp_path)
    found = Group(GROUP).discover()
    assert list(found) == ["alpha", "zed"]
    assert found["zed"].__name__ == "Z"


def test_for_url_takes_the_scheme_as_the_name(tmp_path, monkeypatch):  # ENT-4
    dist(tmp_path, "demo-x", GROUP, {"redis": "@r:Redis"}, r="class Redis: ...\n")
    installed(monkeypatch, tmp_path)
    group = Group(GROUP)
    assert group.for_url("redis://h:1/0") is group.get("redis")
    assert group.for_url("REDIS://h") is group.get("redis")


def test_for_url_reads_scheme_attr_for_a_scheme_a_name_cannot_spell(
    tmp_path, monkeypatch
):
    dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"git": "@g:Git", "other": "@g:Other"},
        g="""
        class Git:
            schemes = ("git+https", "git+ssh")

        class Other:
            schemes = ("x",)
        """,
    )
    installed(monkeypatch, tmp_path)
    group = Group(GROUP, scheme_attr="schemes")
    assert group.for_url("git+ssh://x/y") is group.get("git")


@pytest.fixture
def two(tmp_path, monkeypatch):
    dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"zed": "@m:Z", "alpha": "@m:A"},
        m="class Z: ...\nclass A: ...\n",
    )
    installed(monkeypatch, tmp_path)
    return Group(GROUP)


def test_an_unknown_name_is_a_lookup_error_naming_group_and_installed(two):  # ENT-5
    with pytest.raises(LookupError) as e:
        two.get("nope")
    assert (
        GROUP in str(e.value)
        and "'nope'" in str(e.value)
        and "alpha, zed" in str(e.value)
    )


def test_a_url_error_never_carries_the_url(two):  # ENT-5, Review Focus 1
    with pytest.raises(LookupError) as e:
        two.for_url("amqp://user:hunter2@host/")
    assert "hunter2" not in str(e.value) and "amqp" in str(e.value)
    assert GROUP in str(e.value) and "alpha, zed" in str(e.value)


def test_a_failing_import_is_an_import_error_with_its_cause(
    tmp_path, monkeypatch
):  # ENT-5
    dist(
        tmp_path, "demo-x", GROUP, {"echo": "@m:Echo"}, m='raise RuntimeError("boom")\n'
    )
    installed(monkeypatch, tmp_path)
    with pytest.raises(ImportError) as e:
        Group(GROUP).get("echo")
    assert (
        GROUP in str(e.value) and "'echo'" in str(e.value) and "demo-x" in str(e.value)
    )
    assert isinstance(e.value.__cause__, RuntimeError)


def test_a_missing_attribute_is_an_import_error(tmp_path, monkeypatch):
    dist(tmp_path, "demo-x", GROUP, {"echo": "@m:Gone"}, m="class Echo: ...\n")
    installed(monkeypatch, tmp_path)
    with pytest.raises(ImportError, match="demo-x") as e:
        Group(GROUP).get("echo")
    assert GROUP in str(e.value) and "'echo'" in str(e.value)


def test_an_implementation_that_is_not_a_subclass_of_base_is_a_type_error(
    tmp_path, monkeypatch
):
    dist(tmp_path, "demo-x", GROUP, {"echo": "@m:Echo"}, m="class Echo: ...\n")
    installed(monkeypatch, tmp_path)
    with pytest.raises(TypeError, match="demo-x") as e:
        Group(GROUP, base=Backend).get("echo")
    assert GROUP in str(e.value) and "'echo'" in str(e.value)


def test_a_subclass_of_base_is_accepted(tmp_path, monkeypatch):
    dist(tmp_path, "demo-x", GROUP, {"echo": "@m:Echo"}, m="class Echo: ...\n")
    installed(monkeypatch, tmp_path)
    assert Group(GROUP, base=object).get("echo").__name__ == "Echo"


def test_name_attr_must_equal_the_entrys_name(tmp_path, monkeypatch):
    dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"echo": "@m:Echo", "ok": "@m:Ok"},
        m="""
        class Echo:
            kind = "other"

        class Ok:
            kind = "ok"
        """,
    )
    installed(monkeypatch, tmp_path)
    group = Group(GROUP, name_attr="kind")
    with pytest.raises(TypeError) as e:
        group.get("echo")
    assert (
        "'kind'" in str(e.value)
        and "'other'" in str(e.value)
        and "echo" in str(e.value)
    )
    assert group.get("ok").kind == "ok"


def test_two_distributions_registering_one_name_is_a_type_error_naming_both(
    tmp_path, monkeypatch
):
    dist(tmp_path, "demo-x", GROUP, {"echo": "@m:E"}, m="class E: ...\n")
    dist(tmp_path, "demo-y", GROUP, {"echo": "@n:E"}, n="class E: ...\n")
    installed(monkeypatch, tmp_path)
    with pytest.raises(TypeError, match=r"demo-x.*demo-y|demo-y.*demo-x") as e:
        _ = Group(GROUP).names
    assert GROUP in str(e.value) and "'echo'" in str(e.value)
    assert "installed: echo" in str(e.value)


def test_a_group_with_no_base_takes_any_callable(tmp_path, monkeypatch):  # ENT-2
    dist(
        tmp_path, "demo-x", GROUP, {"make": "@m:make"}, m="def make():\n    return 1\n"
    )
    installed(monkeypatch, tmp_path)
    assert Group(GROUP).get("make")() == 1


def test_required_and_empty_says_to_install_the_distribution(tmp_path):  # ENT-2
    group = Group("none.demo.kubed.io", required=True)
    for _read in range(2):  # every read raises, not the first
        with pytest.raises(RuntimeError, match=r"pip install -e \."):
            _ = group.names


def test_an_empty_group_that_is_not_required_has_no_names():
    assert Group("none.demo.kubed.io").names == ()


def test_a_bad_lifetime_is_refused():
    with pytest.raises(ValueError, match=r"singleton.*transient"):
        Group(GROUP, lifetime="session")


def test_a_miss_does_not_name_a_distribution(two):
    with pytest.raises(LookupError) as e:
        two.get("nope")
    assert "registered by" not in str(e.value)


def test_for_url_tries_the_entry_name_first_and_scans_only_on_a_miss(
    tmp_path, monkeypatch
):
    prefix = dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"redis": "@m:Redis", "other": "@m:Other", "broken": "@b:Broken"},
        m="""
        class Redis:
            schemes = ("redis",)

        class Other:
            schemes = ("redis",)
        """,
        b="raise RuntimeError('only a scan imports this')\n",
    )
    installed(monkeypatch, tmp_path)
    group = Group(GROUP, scheme_attr="schemes")
    assert group.for_url("redis://h").__name__ == "Redis"
    assert not [m for m in _imported(prefix) if m.endswith("_b")]


def test_a_scan_is_reached_only_on_a_miss_and_then_imports_all(tmp_path, monkeypatch):
    dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"git": "@g:Git", "broken": "@b:Broken"},
        g='class Git:\n    schemes = ("git+ssh",)\n',
        b="raise RuntimeError('boom')\n",
    )
    installed(monkeypatch, tmp_path)
    with pytest.raises(ImportError, match="broken"):
        Group(GROUP, scheme_attr="schemes").for_url("git+ssh://x")


def test_a_str_scheme_attr_is_one_scheme_not_a_substring(tmp_path, monkeypatch):
    dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"plain": "@m:Plain"},
        m='class Plain:\n    schemes = "rediss"\n',
    )
    installed(monkeypatch, tmp_path)
    group = Group(GROUP, scheme_attr="schemes")
    assert group.for_url("rediss://h").__name__ == "Plain"
    with pytest.raises(LookupError):
        group.for_url("redis://h")


def test_discover_raises_on_a_broken_entry(tmp_path, monkeypatch):
    dist(tmp_path, "demo-x", GROUP, {"a": "@m:A"}, m="raise RuntimeError('x')\n")
    installed(monkeypatch, tmp_path)
    with pytest.raises(ImportError, match="demo-x"):
        Group(GROUP).discover()


def test_an_implementation_is_imported_once_per_process(tmp_path, monkeypatch):
    from importlib import metadata

    dist(tmp_path, "demo-x", GROUP, {"a": "@m:A"}, m="class A: ...\n")
    installed(monkeypatch, tmp_path)
    calls = []
    real = metadata.EntryPoint.load
    monkeypatch.setattr(
        metadata.EntryPoint, "load", lambda self: calls.append(self.name) or real(self)
    )
    group = Group(GROUP)
    group.get("a")
    group.get("a")
    group.discover()
    assert calls == ["a"]
