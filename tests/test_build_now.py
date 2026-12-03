"""``Container.build_now``: building with no event loop (ENT-1, ENT-11)."""

from __future__ import annotations

import warnings
from functools import partial
from unittest.mock import AsyncMock

import pytest

from kubed.mcp.container import SESSION, SINGLETON, TRANSIENT, Container, Recipe

pytestmark = pytest.mark.unit


class Dep:
    pass


class Wants:
    def __init__(self, dep: Dep) -> None:
        self.dep = dep


class Key:
    pass


def container(**recipes) -> Container:
    c = Container()
    for key, recipe in recipes.items():
        c.register(globals()[key], recipe)
    return c


def test_a_value_is_passed_in():
    c, dep = Container(), Dep()
    c.provide(Dep, dep)
    assert c.build_now(Wants).dep is dep


def test_an_override_is_passed_in():
    c, dep = Container(), Dep()
    c.register(Dep, Recipe(Dep, SINGLETON))
    c.overrides[Dep] = dep
    assert c.build_now(Wants).dep is dep


def test_a_built_singleton_is_reused():
    c, dep = Container(), Dep()
    c.register(Dep, Recipe(Dep, SINGLETON))
    c.built[Dep] = dep
    assert c.build_now(Wants).dep is dep


def test_a_singleton_built_here_is_built_once():
    made = []
    c = Container()
    c.register(Dep, Recipe(lambda: made.append(1) or Dep(), SINGLETON))
    first, second = c.build_now(Wants), c.build_now(Wants)
    assert first.dep is second.dep and len(made) == 1


def test_a_transient_is_built_each_time():
    c = Container()
    c.register(Dep, Recipe(Dep, TRANSIENT))
    assert c.build_now(Wants).dep is not c.build_now(Wants).dep


def test_a_sync_factory_with_its_own_dependency():
    c, dep = Container(), Dep()
    c.provide(Dep, dep)
    c.register(Wants, Recipe(Wants, SINGLETON))

    class Top:
        def __init__(self, wants: Wants) -> None:
            self.wants = wants

    assert c.build_now(Top).wants.dep is dep


async def _async_dep() -> Dep:
    return Dep()


_spy = AsyncMock(return_value=Dep())  # call_count says whether it was called


class _Entered:
    built = 0

    def __init__(self) -> None:
        type(self).built += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None


@pytest.mark.parametrize(
    "factory",
    [_spy, partial(_spy), _Entered],
    ids=["async callable", "partial of one", "async context manager class"],
)
def test_an_async_dependency_is_refused_without_calling_it(factory):
    _Entered.built = 0
    _spy.reset_mock()
    c = Container()
    c.register(Dep, Recipe(factory, SINGLETON))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(LookupError, match="needs the event loop"):
            c.build_now(Wants)
    assert _Entered.built == 0 and _spy.call_count == 0 and Dep not in c.built


def test_a_sync_factory_returning_a_coroutine_is_refused_and_closed():
    def make():
        return _async_dep()

    c = Container()
    c.register(Dep, Recipe(make, SINGLETON))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(LookupError, match="needs the event loop"):
            c.build_now(Wants)


def test_a_session_dependency_is_refused():
    c = Container()
    c.provide(Key, Key())
    c.register(Dep, Recipe(Dep, SESSION, by=Key))
    with pytest.raises(LookupError, match="session"):
        c.build_now(Wants)


class A:
    def __init__(self, b: B) -> None: ...


class B:
    def __init__(self, a: A) -> None: ...


def test_a_cycle_is_refused():
    c = Container()
    c.register(A, Recipe(A, SINGLETON))
    c.register(B, Recipe(B, SINGLETON))
    with pytest.raises(TypeError, match="is a cycle"):
        c.build_now(A)


async def test_a_singleton_being_built_by_resolve_is_not_built_twice():
    import anyio

    made = []
    c = Container()
    c.register(Dep, Recipe(lambda: made.append(1) or Dep(), SINGLETON))
    async with c.locks.setdefault(Dep, anyio.Lock()):  # resolve holds it, mid-build
        with pytest.raises(LookupError, match="being built"):
            c.build_now(Wants)
    assert made == []
