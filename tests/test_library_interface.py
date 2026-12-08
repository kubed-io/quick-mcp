"""The resource library interface: a class declares its tree, ``describe`` checks it (RES-2)."""

from __future__ import annotations

import dataclasses

import pytest

from kubed.mcp import gateway
from kubed.mcp.delivery import Resolved
from kubed.mcp.entrypoints import Group
from kubed.mcp.resources import (
    RESERVED_SCHEMES,
    Caller,
    Entry,
    Library,
    LibraryError,
    collection,
    describe,
    item,
    libraries_group,
    special,
)

pytestmark = pytest.mark.unit


def _rows(cls: type[Library]) -> list[tuple]:
    return [
        (n.kind, n.path, n.name, n.description, n.mime_type)
        for n in describe(cls).nodes
    ]


def test_a_library_declares_its_tree_in_the_order_written() -> None:
    class Notes(Library):
        scheme = "notes"

        @collection("tasks", description="All tasks")
        def tasks(self, caller):
            return []

        @item("tasks/{id}", name="task", mime_type="application/json")
        async def task(self, caller, id):
            return {}

        @special("inbox/_next")
        def next_message(self, caller):
            return None

    shape = describe(Notes)
    assert shape.scheme == "notes"
    assert _rows(Notes) == [
        ("collection", "tasks", "tasks", "All tasks", None),
        ("item", "tasks/{id}", "task", None, "application/json"),
        ("special", "inbox/_next", "next_message", None, None),
    ]
    assert [n.variables for n in shape.nodes] == [(), ("id",), ()]
    assert [n.attr for n in shape.nodes] == ["tasks", "task", "next_message"]


def test_a_special_is_listed_unless_it_says_not() -> None:
    class Inbox(Library):
        scheme = "inbox"

        @collection("inbox")
        def mail(self, caller):
            return []

        @item("inbox/{message_id}")
        def message(self, caller, message_id):
            return None

        @special("inbox/_next", listed=False)
        def next_message(self, caller):
            return None

        @special("inbox/_last")
        def last_message(self, caller):
            return None

    listed = {n.path: n.listed for n in describe(Inbox).nodes}
    assert listed == {
        "inbox": True,
        "inbox/{message_id}": True,
        "inbox/_next": False,
        "inbox/_last": True,
    }


def test_only_a_special_takes_listed() -> None:
    with pytest.raises(TypeError):
        item("x", listed=False)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        collection("x", listed=False)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "path",
    [
        "",
        "notes://x",
        "/x",
        "x/",
        "x//y",
        "inbox/_index.md",
        "inbox/_index.json",
        "_manifest",
    ],
)
def test_an_entry_is_a_path_under_the_scheme(path: str) -> None:
    with pytest.raises(ValueError, match=r"^Entry path '"):
        Entry(path)


@pytest.mark.parametrize("path", ["tasks/a", "inbox/_next", "a.b-c_d"])
def test_an_entry_path_that_is_one_constructs(path: str) -> None:
    assert Entry(path).path == path


def test_a_subclass_inherits_nodes_and_may_replace_one() -> None:
    class Base(Library):
        scheme = "notes"

        @item("a")
        def a(self, caller):
            return "a"

        @item("b")
        def b(self, caller):
            return "b"

        @item("c")
        def c(self, caller):
            return "c"

    class Child(Base):
        @item("a2", name="renamed")
        def a(self, caller):
            return "a2"

        def b(self, caller):  # undecorated: the node is gone
            return "plain"

    paths = {n.path for n in describe(Child).nodes}
    assert paths == {"a2", "c"}
    assert {n.path for n in describe(Base).nodes} == {"a", "b", "c"}


def test_a_templates_variables_are_the_hooks_parameters() -> None:
    class Wrong(Library):
        scheme = "notes"

        @item("tasks/{task_id}")
        def task(self, caller, id):
            return None

    with pytest.raises(LibraryError) as error:
        describe(Wrong)
    message = str(error.value)
    assert "tasks/{task_id}" in message
    assert "task_id" in message and "id" in message
    assert message.startswith("library ")
    assert "is not added:" in message

    class NoCaller(Library):
        scheme = "notes"

        @item("tasks/{id}")
        def task(self, id):
            return None

    with pytest.raises(LibraryError, match="caller"):
        describe(NoCaller)

    class Fine(Library):
        scheme = "notes"

        @item("tasks/{id}")
        def sync(self, caller, id):
            return None

        @item("files/{+path}")
        async def asynchronous(self, caller, path):
            return None

    assert len(describe(Fine).nodes) == 2


@pytest.mark.parametrize(
    "template", ["{?q}", "a/{?q}", "{a*}", "{}", "a/{a", "a}", "x{a}"]
)
def test_only_name_and_plus_name_are_template_syntax(template: str) -> None:
    with pytest.raises(LibraryError):
        item(template)


@pytest.mark.parametrize(
    "template", ["{name}", "{+path}", "a/{name}/b", "files/{+path}"]
)
def test_a_plain_name_and_a_plus_name_pass(template: str) -> None:
    item(template)


@pytest.mark.parametrize("path", ["notes://x", "/x", "x/", "x?y=1", "x//y", ""])
def test_a_path_has_no_scheme_slash_or_query(path: str) -> None:
    for decorator in (collection, item):
        with pytest.raises(LibraryError):
            decorator(path)
    with pytest.raises(LibraryError):
        special(path)


def test_underscore_names_are_specials() -> None:
    with pytest.raises(LibraryError, match="_"):
        special("inbox/next")
    with pytest.raises(LibraryError, match="_"):
        item("inbox/_x")
    with pytest.raises(LibraryError, match="_"):
        collection("_x")
    special("inbox/_next")


@pytest.mark.parametrize("last", ["_index.md", "_index.json", "_manifest"])
def test_kubed_mcps_index_names_are_no_nodes(last: str) -> None:
    for decorator in (special, item, collection):
        with pytest.raises(LibraryError, match="RES-8"):
            decorator(f"x/{last}")


def test_two_nodes_of_one_shape_are_refused() -> None:
    class Twice(Library):
        scheme = "notes"

        @item("tasks/{id}")
        def one(self, caller, id):
            return None

        @item("tasks/{task}")
        def two(self, caller, task):
            return None

    with pytest.raises(LibraryError, match=r"tasks/\{id\}.*tasks/\{task\}|one shape"):
        describe(Twice)


def _with_scheme(scheme: object) -> type[Library]:
    class Odd(Library):
        pass

    if scheme is not None:
        Odd.scheme = scheme  # type: ignore[assignment]
    return Odd


_BAD = (
    'is not a lowercase RFC 3986 scheme without "+": a letter, then letters, digits, '
    '"." or "-"'
)


@pytest.mark.parametrize("scheme", ["notes", "x.y-z", "s3"])
def test_the_scheme_rule_passes(scheme: str) -> None:
    assert describe(_with_scheme(scheme)).scheme == scheme


@pytest.mark.parametrize("scheme", ["NOTES", "2a", "a+b", "a_b", "a b", ""])
def test_the_scheme_rule_refuses(scheme: str) -> None:
    cls = _with_scheme(scheme)
    with pytest.raises(LibraryError) as error:
        describe(cls)
    who = f"{cls.__module__}.{cls.__qualname__}"
    assert str(error.value) == f"library {who} is not added: scheme {scheme!r} {_BAD}"


def test_a_missing_scheme_is_refused() -> None:
    cls = _with_scheme(None)
    with pytest.raises(LibraryError) as error:
        describe(cls)
    who = f"{cls.__module__}.{cls.__qualname__}"
    assert str(error.value) == f"library {who} is not added: it declares no scheme"


@pytest.mark.parametrize("scheme", ["skill", "prompt", "agent", "rule"])
def test_the_plugin_schemes_name_their_owner(scheme: str) -> None:
    cls = _with_scheme(scheme)
    with pytest.raises(LibraryError) as error:
        describe(cls)
    assert str(error.value).endswith(
        f"scheme {scheme!r} belongs to the plugins: skill://, prompt://, agent:// "
        "and rule:// are theirs"
    )


def test_ui_names_mcp_apps() -> None:
    with pytest.raises(LibraryError) as error:
        describe(_with_scheme("ui"))
    assert str(error.value).endswith(
        "scheme 'ui' belongs to MCP Apps: ui:// is for a host to draw"
    )


def test_reserved_schemes_are_the_gateways_plus_ui() -> None:
    assert RESERVED_SCHEMES[:4] == gateway.SCHEMES
    assert RESERVED_SCHEMES[4] == "ui"
    assert len(RESERVED_SCHEMES) == 5


def test_describe_is_cached_per_class() -> None:
    class Notes(Library):
        scheme = "notes"

        @item("a")
        def a(self, caller):
            return None

    assert describe(Notes) is describe(Notes)

    class Other(Notes):
        pass

    assert describe(Other) is not describe(Notes)


def test_describe_is_frozen() -> None:
    shape = describe(_with_scheme("notes"))
    with pytest.raises(dataclasses.FrozenInstanceError):
        shape.scheme = "x"  # type: ignore[misc]


def test_entry_and_caller_are_frozen() -> None:
    entry = Entry("tasks/a")
    assert (entry.name, entry.description, entry.mime_type) == (None, None, None)
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.path = "x"  # type: ignore[misc]

    resolved = Resolved(resources="on", listed=frozenset(), via="mcp", prefix="kb+")
    caller = Caller(delivery=resolved)
    assert caller.prefix == "kb+" == resolved.prefix
    assert dict(caller.query) == {} and dict(caller.headers) == {}
    assert caller.client_info is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        caller.delivery = resolved  # type: ignore[misc]


@pytest.mark.parametrize(
    "name, group",
    [
        ("notes", "resources.notes.kubed.io"),
        ("Two Words", "resources.two-words.kubed.io"),
        ("my_server", "resources.my_server.kubed.io"),
        ("--x--", "resources.x.kubed.io"),
        ("", None),
        ("!!!", None),
    ],
)
def test_the_group_is_named_for_the_server(name: str, group: str | None) -> None:
    found = libraries_group(name)
    if group is None:
        assert found is None
        return
    assert isinstance(found, Group)
    assert found.name == group
    assert found.base is Library
    assert found.name_attr == "scheme"


class _Box(Library):
    scheme = "box"

    @collection("inbox")
    def mail(self, caller):
        return []

    @item("inbox/{message_id}")
    def message(self, caller, message_id):
        return ""

    @special("inbox/_next", listed=False)
    def cursor(self, caller):
        return ""

    @special("inbox/_count")
    def count(self, caller):
        return ""

    @collection("{owner}/files")
    def files(self, caller, owner):
        return []

    @item("{owner}/files/{+path}")
    def file(self, caller, owner, path):
        return ""

    @item("{owner}/{kind}")
    def thing(self, caller, owner, kind):
        return ""

    @item("schema")
    def schema(self, caller):
        return ""


def _members(cls: type[Library], attr: str) -> tuple[str, ...]:
    shape = describe(cls)
    nodes = {n.attr: n for n in shape.nodes}
    return tuple(n.attr for n in shape.members(nodes[attr]))


def test_a_node_belongs_to_the_nearest_collection() -> None:
    assert _members(_Box, "mail") == ("message", "cursor", "count")
    assert _members(_Box, "files") == ("file",)
    belongs = {a for c in ("mail", "files") for a in _members(_Box, c)}
    assert "schema" not in belongs
    assert "thing" not in belongs

    class Deeper(Library):
        scheme = "deeper"

        @collection("inbox")
        def mail(self, caller):
            return []

        @collection("inbox/{box}")
        def sub(self, caller, box):
            return []

        @item("inbox/{box}/{n}")
        def nth(self, caller, box, n):
            return ""

    assert _members(Deeper, "sub") == ("nth",)
    assert _members(Deeper, "mail") == ("sub",)

    class Named(Library):
        scheme = "named"

        @collection("{name}/files")
        def files(self, caller, name):
            return []

        @item("{owner}/files/{+path}")
        def file(self, caller, owner, path):
            return ""

    assert _members(Named, "files") == ()
