"""The registry: mcp.add_library, the reserved schemes, one library per scheme (RES-4..6)."""

from __future__ import annotations

import logging
import weakref

import pytest

from kubed.mcp import QuickMCP
from kubed.mcp._libraries import _LIBRARIES
from kubed.mcp.resources import Library, LibraryError
from tests.library_server import Notes, served

pytestmark = pytest.mark.unit

WHO = f"{Notes.__module__}.{Notes.__qualname__}"


def _library(scheme, name="Other"):
    attrs = {} if scheme is ... else {"scheme": scheme}
    cls = type(name, (Library,), attrs)
    cls.__module__ = __name__
    return cls()


def test_add_library_takes_an_instance_and_returns_it():
    mcp = QuickMCP("t")
    notes = Notes()
    assert mcp.add_library(notes) is notes
    assert mcp.libraries == (Notes,)

    class Tasks(Library):
        scheme = "tasks"

    mcp.add_library(Tasks())
    assert mcp.libraries == (Notes, Tasks)


def test_a_class_is_a_type_error_that_says_to_pass_an_instance():
    mcp = QuickMCP("t")
    with pytest.raises(TypeError) as err:
        mcp.add_library(Notes)
    assert str(err.value) == (
        "add_library takes an instance of a Library subclass, got the class Notes: "
        "a class is registered by an entry point"
    )
    for value, got in (("x", "str"), (None, "NoneType"), (object(), "object")):
        with pytest.raises(TypeError, match=f"got {got}"):
            mcp.add_library(value)
    assert mcp.libraries == ()


async def test_the_container_gives_the_instance_that_was_added():
    notes = Notes()
    mcp = served(notes)
    assert await mcp.resolve(Notes) is notes
    fake = Notes()
    mcp.override(Notes, fake)
    assert await mcp.resolve(Notes) is fake


REFUSALS = [
    pytest.param(
        _library(...),
        f"library {__name__}.Other is not added: it declares no scheme",
        id="no-scheme",
    ),
    pytest.param(
        _library("A2A"),
        f"library {__name__}.Other is not added: scheme 'A2A' is not a lowercase "
        'RFC 3986 scheme without "+": a letter, then letters, digits, "." or "-"',
        id="bad-scheme",
    ),
    *(
        pytest.param(
            _library(scheme),
            f"library {__name__}.Other is not added: scheme '{scheme}' belongs to "
            "the plugins: skill://, prompt://, agent:// and rule:// are theirs",
            id=scheme,
        )
        for scheme in ("skill", "prompt", "agent", "rule")
    ),
    pytest.param(
        _library("ui"),
        f"library {__name__}.Other is not added: scheme 'ui' belongs to MCP Apps: "
        "ui:// is for a host to draw",
        id="ui",
    ),
    pytest.param(
        _library("notes"),
        f"library {__name__}.Other is not added: notes:// is already served by "
        f"library {WHO}",
        id="second-on-a-scheme",
    ),
]


@pytest.mark.parametrize(("library", "message"), REFUSALS)
def test_every_refusal_has_its_exact_message(library, message):
    mcp = served(Notes())
    with pytest.raises(LibraryError) as err:
        mcp.add_library(library)
    assert isinstance(err.value, ValueError)
    assert str(err.value) == message


def test_the_servers_own_resource_is_refused_with_its_exact_message():
    mcp = QuickMCP("t")
    mcp.resource("notes://x")(own)
    with pytest.raises(LibraryError) as err:
        mcp.add_library(Notes())
    assert str(err.value) == (
        f"library {WHO} is not added: the server has its own resource at notes://x, "
        "and notes:// is the library's"
    )


@pytest.mark.parametrize(("library", "message"), REFUSALS)
async def test_a_refused_library_leaves_nothing(library, message):
    mcp = served(Notes())
    before = mcp._container.values.copy(), mcp._container.recipes.copy()
    with pytest.raises(LibraryError):
        mcp.add_library(library)
    assert mcp.libraries == (Notes,)
    assert (mcp._container.values, mcp._container.recipes) == before
    assert type(library) not in mcp._container.values


def test_a_refused_library_can_be_added_once_the_cause_is_gone():
    mcp = QuickMCP("t")
    mcp.resource("notes://x")(own)
    with pytest.raises(LibraryError):
        mcp.add_library(Notes())
    assert mcp.libraries == ()
    assert _LIBRARIES[mcp.server].schemes == frozenset()
    mcp.server.local_provider.remove_resource("notes://x")
    mcp.add_library(Notes())
    assert mcp.libraries == (Notes,)


def test_two_libraries_on_one_scheme_name_both():
    mcp = served(Notes())

    class Again(Library):
        scheme = "notes"

    with pytest.raises(LibraryError, match=f"already served by library {WHO}"):
        mcp.add_library(Again())
    assert mcp.libraries == (Notes,)


@pytest.mark.parametrize(
    ("uri", "shown"),
    [
        ("notes://x", "notes://x"),
        ("notes://{id}", "notes://{id}"),
        ("NOTES://x", "notes://x"),  # FastMCP lowercases the scheme it stores
    ],
)
def test_the_servers_own_resource_under_the_scheme_refuses_the_library(uri, shown):
    mcp = QuickMCP("t")
    if "{" in uri:

        def own_template(id: str) -> str:
            return id

        mcp.server.resource(uri)(own_template)
    else:
        mcp.server.resource(uri)(own)
    with pytest.raises(LibraryError) as err:
        mcp.add_library(Notes())
    assert str(err.value) == (
        f"library {WHO} is not added: the server has its own resource at {shown}, "
        "and notes:// is the library's"
    )
    assert mcp.libraries == ()


def test_without_the_store_a_library_is_added_with_a_warning(caplog):
    mcp = QuickMCP("t")
    del mcp.server.local_provider._components
    with caplog.at_level(logging.WARNING, logger="kubed.mcp.plugins"):
        mcp.add_library(Notes())
    # Once for the library's resource check, once for its tool check (DLV-7).
    assert caplog.text.count("LocalProvider has no _components") == 2
    assert caplog.text.count("own resources are not checked") == 1
    assert caplog.text.count("own tools are not checked") == 1
    assert mcp.libraries == (Notes,)


def own() -> str:
    return "x"


@pytest.mark.parametrize("uri", ["notes://x", "NOTES://{id}", " notes://x"])
def test_mcp_resource_refuses_a_libraries_scheme(uri):
    mcp = served(Notes())
    with pytest.raises(
        ValueError, match=r"reserved for library .*Notes in a server that has it"
    ):
        mcp.resource(uri)


def test_mcp_resource_refusal_message():
    mcp = served(Notes())
    with pytest.raises(ValueError) as err:
        mcp.resource("notes://x")
    assert str(err.value) == (
        f"notes://x: notes:// is reserved for library {WHO} in a server that has it"
    )


def test_other_schemes_and_a_server_with_no_library_are_fastmcps():
    mcp = served(Notes())
    assert mcp.resource("other://x")(own) is own
    assert QuickMCP("t").resource("notes://x")(own) is own


def test_mcp_server_resource_is_not_checked():
    mcp = served(Notes())
    mcp.server.resource("notes://x")(own)


def test_the_plugins_own_refusal_is_unchanged(tmp_path):
    mcp = served(Notes())
    (tmp_path / "skills").mkdir()
    mcp.add_plugin(tmp_path)
    with pytest.raises(
        ValueError, match=r"reserved for the plugins in a server that has one"
    ):
        mcp.resource("prompt://x")
    with pytest.raises(ValueError, match="reserved for library"):
        mcp.resource("notes://x")


def test_the_registry_knows_the_schemes():
    mcp = served(Notes())
    assert _LIBRARIES[mcp.server].schemes == frozenset({"notes"})
    assert _LIBRARIES[mcp.server].classes == (Notes,)
    # Keyed by the server weakly, and its value holds the server weakly too, so the
    # entry goes when the server does.
    assert isinstance(_LIBRARIES, weakref.WeakKeyDictionary)
    assert not any(v is mcp.server for v in vars(_LIBRARIES[mcp.server]).values())
