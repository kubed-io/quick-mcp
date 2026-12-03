import sys
from typing import Literal

import pytest
from entrypoint_dists import dist, fake_modules, installed  # noqa: F401
from fastmcp import Client
from pydantic import BaseModel, TypeAdapter

from kubed.mcp import Inject, QuickMCP
from kubed.mcp.entrypoints import Group, Implementations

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


def test_a_scan_goes_past_a_broken_sibling(tmp_path, monkeypatch):  # ENT-4, ENT-5
    dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"git": "@g:Git", "broken": "@b:Broken"},
        g='class Git:\n    schemes = ("git+ssh",)\n',
        b="raise RuntimeError('boom')\n",
    )
    installed(monkeypatch, tmp_path)
    group = Group(GROUP, scheme_attr="schemes")
    assert group.for_url("git+ssh://x").__name__ == "Git"
    with pytest.raises(ImportError, match="broken"):  # a direct get still raises
        group.get("broken")


def test_a_scan_that_finds_nothing_names_the_broken_sibling(tmp_path, monkeypatch):
    dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"git": "@g:Git", "broken": "@b:Broken"},
        g='class Git:\n    schemes = ("git+ssh",)\n',
        b="raise RuntimeError('boom')\n",
    )
    installed(monkeypatch, tmp_path)
    with pytest.raises(LookupError, match="not an installed scheme") as caught:
        Group(GROUP, scheme_attr="schemes").for_url("amqp://x")
    assert "'broken' (registered by demo-x)" in str(caught.value)
    assert isinstance(caught.value.__cause__, ImportError)


def test_a_distribution_names_itself_in_the_empty_group_error():
    with pytest.raises(RuntimeError, match="install kubed-mcp "):
        assert Group(
            "none.demo.kubed.io", required=True, distribution="kubed-mcp"
        ).names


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


class EchoConfig(BaseModel):
    kind: Literal["echo"]
    text: str = ""


class ShoutConfig(BaseModel):
    kind: Literal["shout"]


class Echo(Backend):
    config = EchoConfig


class Shout(Backend):
    config = ShoutConfig


class Fake(Backend):
    pass


def _configs(tmp_path, monkeypatch, **extra):
    """Two installed entries whose modules hold config models."""
    dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"echo": "@m:Echo", "shout": "@m:Shout", **extra.pop("points", {})},
        m="""
        from typing import Literal
        from pydantic import BaseModel

        class EchoConfig(BaseModel):
            kind: Literal["echo"]
            text: str = ""

        class ShoutConfig(BaseModel):
            kind: Literal["shout"]

        class Echo:
            config = EchoConfig

        class Shout:
            config = ShoutConfig
        """,
        **extra,
    )
    installed(monkeypatch, tmp_path)
    return Group(GROUP)


def test_union_of_two_is_discriminated_on_the_field(tmp_path, monkeypatch):  # ENT-6
    group = _configs(tmp_path, monkeypatch)
    adapter = TypeAdapter(group.union("config", discriminator="kind"))
    assert type(adapter.validate_python({"kind": "shout"})).__name__ == "ShoutConfig"
    with pytest.raises(ValueError, match="kind"):
        adapter.validate_python({"kind": "other"})


def test_union_of_one_is_that_model_alone(tmp_path, monkeypatch):  # ENT-6
    dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"echo": "@m:Echo"},
        m="""
        from typing import Literal
        from pydantic import BaseModel

        class EchoConfig(BaseModel):
            kind: Literal["echo"]

        class Echo:
            config = EchoConfig
        """,
    )
    installed(monkeypatch, tmp_path)
    assert Group(GROUP).union("config", discriminator="kind").__name__ == "EchoConfig"


@pytest.mark.parametrize(
    "field",
    ["kind: str", 'kind: Literal["other"]', 'other: str = ""'],
)
def test_a_model_that_does_not_narrow_the_discriminator_is_a_type_error(
    tmp_path, monkeypatch, field
):  # ENT-6
    dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"echo": "@m:Echo"},
        m=f"""
        from typing import Literal
        from pydantic import BaseModel

        class BadConfig(BaseModel):
            {field}

        class Echo:
            config = BadConfig
        """,
    )
    installed(monkeypatch, tmp_path)
    with pytest.raises(TypeError, match="BadConfig") as e:
        Group(GROUP).union("config", discriminator="kind")
    assert GROUP in str(e.value) and "'echo'" in str(e.value)


def test_a_model_that_is_not_a_model_is_a_type_error(tmp_path, monkeypatch):  # ENT-6
    dist(
        tmp_path,
        "demo-x",
        GROUP,
        {"echo": "@m:Echo"},
        m="class Echo:\n    config = int\n",
    )
    installed(monkeypatch, tmp_path)
    with pytest.raises(TypeError, match="int"):
        Group(GROUP).union("config", discriminator="kind")


def test_union_of_an_empty_group_is_a_type_error_naming_it():  # ENT-6
    with pytest.raises(TypeError, match=r"none\.demo\.kubed\.io"):
        Group("none.demo.kubed.io").union("config", discriminator="kind")


def test_union_imports_every_implementation(tmp_path, monkeypatch):  # ENT-6
    prefix_a = dist(
        tmp_path, "demo-x", GROUP, {"a": "@a:A"}, a="class A:\n    config = None\n"
    )
    prefix_b = dist(
        tmp_path, "demo-y", GROUP, {"b": "@b:B"}, b="class B:\n    config = None\n"
    )
    installed(monkeypatch, tmp_path)
    with pytest.raises(TypeError):
        Group(GROUP).union("config", discriminator="kind")
    assert _imported(prefix_a) and _imported(prefix_b)


def test_the_union_is_fixed_when_taken(tmp_path, monkeypatch):  # ENT-7
    group = _configs(tmp_path, monkeypatch)
    first = group.union("config", discriminator="kind")

    class LateConfig(BaseModel):
        kind: Literal["late"]

    class Late(Backend):
        config = LateConfig

    group.add("late", Late)
    assert group.union("config", discriminator="kind") is first
    assert "late" in group.names
    with pytest.raises(ValueError, match="kind"):
        TypeAdapter(first).validate_python({"kind": "late"})


def test_add_shows_in_names_get_and_discover():  # ENT-7
    group = Group(GROUP, base=Backend)
    with group.add("fake", Fake):
        assert group.names == ("fake",) and group.get("fake") is Fake
        assert group.discover() == {"fake": Fake}
    assert group.names == ()


def test_add_is_checked_as_an_installed_one_is():  # ENT-7
    group = Group(GROUP, base=Backend)
    with pytest.raises(TypeError) as e:
        group.add("fake", object)
    assert GROUP in str(e.value) and "'fake'" in str(e.value)
    with pytest.raises(TypeError, match="'kind'"):
        Group(GROUP, name_attr="kind").add("fake", Fake)
    assert group.names == ()


def test_add_refuses_a_name_that_is_installed_or_added(tmp_path, monkeypatch):  # ENT-7
    group = _configs(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="echo") as e:
        group.add("echo", Fake)
    assert GROUP in str(e.value)
    group.add("mine", Fake)
    with pytest.raises(ValueError, match="mine"):
        group.add("mine", Fake)


def test_replace_shadows_the_installed_one_and_remove_restores_it(
    tmp_path, monkeypatch
):
    group = _configs(tmp_path, monkeypatch)
    assert group.get("echo").__name__ == "Echo"
    handle = group.add("echo", Fake, replace=True)
    assert group.get("echo") is Fake
    handle.remove()
    assert group.get("echo").__name__ == "Echo"
    assert group.names == ("echo", "shout")


def test_replacing_an_addition_and_removing_restores_the_first():  # ENT-7
    group = Group(GROUP)

    class Other(Backend):
        pass

    first = group.add("fake", Fake)
    second = group.add("fake", Other, replace=True)
    assert group.get("fake") is Other
    second.remove()
    assert group.get("fake") is Fake
    first.remove()
    assert group.names == ()


def test_remove_twice_is_harmless():  # ENT-7
    group = Group(GROUP)
    first = group.add("fake", Fake)
    first.remove()
    group.add("fake", Fake)
    first.remove()  # does not take the second addition away
    assert group.names == ("fake",)


def _classes(same):
    """Three implementations: one class three times, or three distinct classes."""
    if same:
        return Fake, Fake, Fake
    return Fake, type("Two", (Backend,), {}), type("Three", (Backend,), {})


@pytest.mark.parametrize("same", [True, False])
def test_removing_the_older_of_two_leaves_the_newer(same):  # ENT-7
    one, two, _ = _classes(same)
    group = Group(GROUP)
    a = group.add("fake", one)
    b = group.add("fake", two, replace=True)
    a.remove()
    assert group.names == ("fake",) and group.get("fake") is two
    b.remove()
    assert group.names == ()


@pytest.mark.parametrize("same", [True, False])
def test_removing_in_either_order_never_brings_back_a_removed_one(same):  # ENT-7
    one, two, _ = _classes(same)
    group = Group(GROUP)
    a = group.add("fake", one)
    b = group.add("fake", two, replace=True)
    a.remove()
    b.remove()
    assert group.names == ()
    with pytest.raises(LookupError):
        group.get("fake")


@pytest.mark.parametrize("same", [True, False])
@pytest.mark.parametrize(
    "order", [(0, 1, 2), (2, 1, 0), (1, 0, 2), (1, 2, 0), (0, 2, 1)]
)
def test_three_deep_resolves_to_the_newest_left(same, order):  # ENT-7
    classes = _classes(same)
    group = Group(GROUP)
    handles = [group.add("fake", classes[0])]
    handles += [group.add("fake", c, replace=True) for c in classes[1:]]
    live = [0, 1, 2]
    for i in order:
        handles[i].remove()
        handles[i].remove()  # idempotent
        live.remove(i)
        if live:
            assert group.get("fake") is classes[max(live)]
        else:
            assert group.names == ()


def test_a_replaced_installed_entry_returns_when_the_stack_empties(
    tmp_path, monkeypatch
):
    group = _configs(tmp_path, monkeypatch)
    a = group.add("echo", Fake, replace=True)
    b = group.add("echo", Echo, replace=True)
    a.remove()
    assert group.get("echo") is Echo
    b.remove()
    assert group.get("echo").__name__ == "Echo" and group.get("echo") is not Echo


def test_an_added_name_is_found_by_for_url_and_listed_in_errors(tmp_path, monkeypatch):
    group = _configs(tmp_path, monkeypatch)
    with group.add("fake", Fake):
        assert group.for_url("fake://x") is Fake
        with pytest.raises(LookupError, match="echo, fake, shout"):
            group.get("nope")
    with pytest.raises(LookupError, match="echo, shout") as e:
        group.for_url("fake://x")
    assert "fake," not in str(e.value)


# --- Implementations and mcp.add_group -------------------------------------------------

BUILT: list[object] = []


class Store:
    pass


class Counter:
    pass


class Keyed(Backend):
    kind = "keyed"

    def __init__(self, store: Store) -> None:
        self.store = store
        BUILT.append(self)


class Plain(Backend):
    kind = "plain"


_KEYED_INIT = Keyed.__init__


class Service:
    def __init__(self, backends: Implementations[Backend]) -> None:
        self.backends = backends


@pytest.fixture
def served():
    BUILT.clear()

    def make(lifetime="singleton"):
        mcp = QuickMCP("t", environ={})
        mcp.singleton(Store)
        group = Group(GROUP, base=Backend, name_attr="kind", lifetime=lifetime)
        group.add("keyed", Keyed)
        group.add("plain", Plain)
        mcp.add_group(group)
        return mcp, group

    return make


async def test_a_tool_takes_implementations_and_loads_by_name(served):  # ENT-9, ENT-10
    mcp, _ = served()

    @mcp.tool
    async def run(kind: str, backends: Inject[Implementations[Backend]]) -> str:
        return type(await backends.load(kind)).__name__

    async with Client(mcp.server) as client:
        assert (await client.call_tool("run", {"kind": "keyed"})).data == "Keyed"
        assert (await client.call_tool("run", {"kind": "plain"})).data == "Plain"


async def test_an_implementation_is_built_by_annotation_with_nothing_wrapped(
    served,
):  # ENT-1
    mcp, _ = served()
    store = await mcp.resolve(Store)

    @mcp.tool
    async def run(backends: Inject[Implementations[Backend]]) -> bool:
        built = await backends.load("keyed")
        return built.store is store and Keyed.__init__ is _KEYED_INIT

    async with Client(mcp.server) as client:
        assert (await client.call_tool("run", {})).data is True


async def test_a_singleton_group_builds_once_and_keeps_it(served):  # ENT-10
    mcp, _ = served()

    @mcp.tool
    async def run(backends: Inject[Implementations[Backend]]) -> bool:
        return await backends.load("keyed") is await backends.load("keyed")

    async with Client(mcp.server) as client:
        assert (await client.call_tool("run", {})).data is True
        assert (await client.call_tool("run", {})).data is True
    assert len(BUILT) == 1


async def test_a_transient_group_builds_once_per_call(served):  # DI-8
    mcp, _ = served("transient")

    @mcp.tool
    async def run(backends: Inject[Implementations[Backend]]) -> bool:
        return await backends.load("keyed") is await backends.load("keyed")

    async with Client(mcp.server) as client:
        assert (await client.call_tool("run", {})).data is True
        assert len(BUILT) == 1
        assert (await client.call_tool("run", {})).data is True
        assert len(BUILT) == 2


async def test_load_answers_only_the_groups_names(served):  # ENT-10, ENT-5
    mcp, _ = served()
    mcp.singleton(Counter)

    @mcp.tool
    async def run(backends: Inject[Implementations[Backend]]) -> str:
        try:
            await backends.load("Counter")
        except LookupError as error:
            return str(error)
        return "loaded"

    async with Client(mcp.server) as client:
        said = (await client.call_tool("run", {})).data
    assert "'Counter'" in said and "keyed, plain" in said


async def test_names_are_the_groups_names(served):
    mcp, group = served()
    backends = await mcp.resolve(Implementations[Backend])
    assert backends.names == group.names == ("keyed", "plain")


async def test_a_singleton_cannot_take_a_transient_groups_implementations(
    served,
):  # ENT-10, DI-9
    mcp, _ = served("transient")
    mcp.singleton(Service)
    with pytest.raises(
        TypeError,
        match=r"Service is a singleton and cannot depend on .*Implementations.*transient",
    ):
        await mcp.resolve(Service)


async def test_override_replaces_one_implementation(served):  # ENT-8
    mcp, _ = served()
    fake = Keyed(Store())
    mcp.override(Keyed, fake)
    backends = await mcp.resolve(Implementations[Backend])
    assert await backends.load("keyed") is fake
    assert isinstance(await backends.load("plain"), Plain)


async def test_an_explicit_recipe_for_the_class_wins(served):  # ENT-10
    mcp, _ = served()
    mine = Keyed(Store())
    mcp.singleton(Keyed, lambda: mine)
    backends = await mcp.resolve(Implementations[Backend])
    assert await backends.load("keyed") is mine


def test_add_group_without_a_base_is_a_type_error():  # ENT-9
    with pytest.raises(TypeError, match="base"):
        QuickMCP("t", environ={}).add_group(Group(GROUP))


def test_add_group_twice_for_one_base_is_a_value_error():  # ENT-9
    mcp = QuickMCP("t", environ={})
    mcp.add_group(Group(GROUP, base=Backend))
    with pytest.raises(ValueError, match=rf"{GROUP}.*other\.kubed\.io"):
        mcp.add_group(Group("other.kubed.io", base=Backend))


def test_add_group_after_serving_starts_is_a_runtime_error():  # ENT-9
    mcp = QuickMCP("t", environ={})
    mcp.server.http_app()
    with pytest.raises(RuntimeError, match="serving"):
        mcp.add_group(Group(GROUP, base=Backend))


async def test_mcp_resolve_of_implementations_is_a_singleton_outside_a_call(
    served,
):  # DI-18
    mcp, _ = served()
    assert isinstance(
        await (await mcp.resolve(Implementations[Backend])).load("plain"), Plain
    )


class Sess:
    pass


class NeedsSess(Backend):
    kind = "needs"

    def __init__(self, sess: Sess) -> None:
        self.sess = sess


async def test_a_load_time_lifetime_clash_names_the_group(served):  # ENT-10, DI-9
    mcp, group = served()
    mcp.transient(Sess)
    group.add("needs", NeedsSess)
    backends = await mcp.resolve(Implementations[Backend])
    with pytest.raises(
        TypeError, match=rf"{GROUP} is a singleton group.*NeedsSess.*Sess"
    ):
        await backends.load("needs")


_MODULE = """
from test_entrypoints import Backend, Store


class Echo(Backend):
    kind = "echo"

    def __init__(self, store: Store) -> None:
        self.store = store
"""


async def test_an_installed_entry_point_loads_through_implementations(
    tmp_path, monkeypatch
):  # ENT-9, ENT-10
    prefix = dist(tmp_path, "demo-x", GROUP, {"echo": "@echo:Echo"}, echo=_MODULE)
    installed(monkeypatch, tmp_path)
    mcp = QuickMCP("t", environ={})
    mcp.singleton(Store)
    mcp.add_group(Group(GROUP, base=Backend, name_attr="kind"))

    @mcp.tool
    async def run(backends: Inject[Implementations[Backend]]) -> str:
        built = await backends.load("echo")
        return f"{type(built).__name__} {isinstance(built.store, Store)}"

    async with Client(mcp.server) as client:
        assert (await client.call_tool("run", {})).data == "Echo True"
    assert _imported(prefix)


async def test_add_group_resolve_and_names_import_nothing(tmp_path, monkeypatch):
    prefix = dist(tmp_path, "demo-x", GROUP, {"echo": "@echo:Echo"}, echo=_MODULE)
    installed(monkeypatch, tmp_path)
    mcp = QuickMCP("t", environ={})
    mcp.singleton(Store)
    mcp.add_group(Group(GROUP, base=Backend, name_attr="kind"))
    backends = await mcp.resolve(Implementations[Backend])
    assert backends.names == ("echo",)
    assert not _imported(prefix)
    await backends.load("echo")
    assert _imported(prefix)
