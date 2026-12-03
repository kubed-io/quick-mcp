"""The container: recipes keyed by type, built on first use, kept for their lifetime.

A recipe is a factory and a lifetime. A factory's parameters annotated with a
registered type are built first and passed in; any other parameter must have a
default. A factory may be sync or async, and when what it returns is an async context
manager, the container enters it and exits it at teardown. Three lifetimes, longest
first:

- **singleton:** once per container, kept until the server shuts down;
- **session:** once per value of its ``by`` key, kept until the value goes unused
  for ``ttl`` seconds or is ended;
- **transient:** once per call, kept until the call ends.

A longer lifetime never depends on a shorter one, so a singleton that asks for a
session or a transient is refused when it is built.
"""

from __future__ import annotations

import functools
import inspect
import math
import sys
import typing
import weakref
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

import anyio

SINGLETON, SESSION, TRANSIENT = "singleton", "session", "transient"
_RANK = {TRANSIENT: 0, SESSION: 1, SINGLETON: 2}

# What an unregistered key's LookupError adds, keyed by "module.qualname", so this
# module imports nothing for the types it names.
_HINTS = {
    "docket.docket.Docket": ("pass kubed.mcp.tasks.TasksComponent() in components="),
}


@dataclass(frozen=True)
class Recipe:
    factory: Any
    lifetime: str
    by: Any = None
    ttl: float = math.inf


@dataclass
class _Session:
    """Every session built for one value of one ``by`` key, ended together."""

    stack: AsyncExitStack = field(default_factory=AsyncExitStack)
    built: dict[Any, Any] = field(default_factory=dict)
    locks: dict[Any, anyio.Lock] = field(default_factory=dict)
    ttl: float = math.inf
    used: float = field(default_factory=lambda: monotonic())


@dataclass
class _Call:
    """One call's transients, and the stack their context managers exit on."""

    container: Container
    built: dict[Any, Any] = field(default_factory=dict)
    stack: AsyncExitStack = field(default_factory=AsyncExitStack)


_CALL: ContextVar[_Call | None] = ContextVar("kubed_mcp_call", default=None)

# The container behind each FastMCP server, for a call that runs outside QuickMCP's
# middleware (a background task's worker): found through the request's Context.
SERVING: weakref.WeakKeyDictionary[Any, Container] = weakref.WeakKeyDictionary()

# The container a ``work`` function's worker resolves from: set by the tasks component
# before its Docket's worker task is created, so every task the worker runs inherits it.
WORKER: ContextVar[Container | None] = ContextVar("kubed_mcp_worker", default=None)


def name_of(key: Any) -> str:
    if typing.get_origin(key) is not None:  # a subscripted key names its argument too
        return repr(key)
    return getattr(key, "__qualname__", None) or repr(key)


def _key_of(annotation: Any) -> Any:
    """The key a parameter asks for: its type, or the type inside ``Annotated``."""
    if typing.get_origin(annotation) is typing.Annotated:
        return typing.get_args(annotation)[0]
    return annotation


def _globals_of(factory: Any) -> dict[str, Any]:
    """The globals of the function the signature is read from.

    A class reads, as ``inspect.signature`` does, the first of ``__new__`` and
    ``__init__`` its MRO defines in Python; any other callable that is not a function
    reads its class's ``__call__``.
    """
    seen = set()
    while id(factory) not in seen:
        seen.add(id(factory))
        if isinstance(factory, functools.partial):
            factory = factory.func
        elif hasattr(factory, "__wrapped__"):
            factory = factory.__wrapped__
        else:
            break
    else:
        raise ValueError(f"wrapper loop when unwrapping {name_of(factory)}")
    if inspect.isclass(factory):
        for base in factory.__mro__:
            for method in ("__new__", "__init__"):
                found = base.__dict__.get(method)
                found = inspect.unwrap(getattr(found, "__func__", found))
                if hasattr(found, "__globals__"):
                    return found.__globals__
        return {}
    if not (inspect.isroutine(factory) or hasattr(factory, "__globals__")):
        factory = type(factory).__call__
    return getattr(factory, "__globals__", {})


def _parameters(factory: Any) -> list[inspect.Parameter]:
    """A factory's parameters, string annotations evaluated; never its return."""
    options: dict[str, Any] = {}
    if sys.version_info >= (3, 14):
        # PEP 649 defers annotations; evaluating them whole would read the return,
        # which may name a type that is gone. FORWARDREF leaves an unresolved name as
        # a ForwardRef.
        import annotationlib

        options["annotation_format"] = annotationlib.Format.FORWARDREF
    try:
        parameters = list(inspect.signature(factory, **options).parameters.values())
    except ValueError:  # a builtin with no signature takes nothing from us
        return []
    namespace = _globals_of(factory)
    return [
        p.replace(annotation=_evaluated(p.annotation, namespace)) for p in parameters
    ]


def _evaluated(annotation: Any, namespace: dict[str, Any]) -> Any:
    """``annotation`` with a string, or a 3.14 ``ForwardRef``, evaluated in
    ``namespace``; an unknown name is a ``NameError``."""
    if isinstance(annotation, typing.ForwardRef):
        annotation = annotation.__forward_arg__
    return eval(annotation, namespace) if isinstance(annotation, str) else annotation


_LOOP = "{} needs the event loop to build: it can't be built before serving"


def _needs_the_loop(factory: Any) -> bool:
    """Whether ``factory`` is async, or is an async context manager class."""
    if inspect.iscoroutinefunction(factory) or inspect.isasyncgenfunction(factory):
        return True
    return inspect.isclass(factory) and hasattr(factory, "__aenter__")


class Container:
    def __init__(self) -> None:
        self.recipes: dict[Any, Recipe] = {}
        self.values: dict[Any, Any] = {}
        self.overrides: dict[Any, Any] = {}
        self.built: dict[Any, Any] = {}  # the singletons
        self.sessions: dict[tuple[Any, Any], _Session] = {}
        self.stack = AsyncExitStack()
        self.locks: dict[Any, anyio.Lock] = {}

    def register(self, key: Any, recipe: Recipe) -> None:
        self.values.pop(key, None)
        self.recipes[key] = recipe

    def provide(self, key: Any, value: Any) -> None:
        """``key`` resolves to ``value``, built by its caller and never torn down."""
        self.recipes.pop(key, None)
        self.values[key] = value

    def knows(self, key: Any) -> bool:
        try:
            return key in self.overrides or key in self.values or key in self.recipes
        except TypeError:  # an unhashable annotation is never a key
            return False

    def lifetime_of(self, key: Any) -> str | None:
        """The lifetime ``key`` is built with, or None for a value or an override."""
        if key in self.overrides or key in self.values:
            return None
        recipe = self.recipes.get(key)
        return recipe.lifetime if recipe else None

    async def resolve(self, key: Any, path: tuple[Any, ...] = ()) -> Any:
        if key in self.overrides:
            return self.overrides[key]
        if key in self.values:
            return self.values[key]
        if key not in self.recipes:
            hint = _HINTS.get(f"{getattr(key, '__module__', '')}.{name_of(key)}")
            raise LookupError(
                f"{name_of(key)} is not registered with this QuickMCP"
                + (f": {hint}" if hint else "")
            )
        if key in path:
            cycle = " -> ".join(name_of(k) for k in (*path, key))
            raise TypeError(f"{cycle} is a cycle")
        recipe, path = self.recipes[key], (*path, key)
        if recipe.lifetime == SINGLETON:
            return await self._once(self, key, recipe, path)
        if recipe.lifetime == SESSION:
            return await self._session(key, recipe, path)
        call = _CALL.get()
        if call is None or call.container is not self:  # no call: nothing to share
            return await self._build(key, recipe, path, self.stack)
        if key not in call.built:  # one call resolves its parameters one at a time
            call.built[key] = await self._build(key, recipe, path, call.stack)
        return call.built[key]

    async def _once(self, owner: Container | _Session, key, recipe, path) -> Any:
        """Built once into ``owner``, however many calls ask for it at once."""
        if key not in owner.built:
            async with owner.locks.setdefault(key, anyio.Lock()):
                if key not in owner.built:
                    built = await self._build(key, recipe, path, owner.stack)
                    owner.built[key] = built
        return owner.built[key]

    async def _session(self, key: Any, recipe: Recipe, path: tuple[Any, ...]) -> Any:
        slot = (recipe.by, await self.resolve(recipe.by, path))
        now = monotonic()
        stale = [
            s for s, open_ in self.sessions.items() if now - open_.used > open_.ttl
        ]
        for gone in stale:
            await self.sessions.pop(gone).stack.aclose()
        session = self.sessions.setdefault(slot, _Session())
        session.used, session.ttl = now, min(session.ttl, recipe.ttl)
        return await self._once(session, key, recipe, path)

    async def _build(self, key, recipe: Recipe, path, stack: AsyncExitStack) -> Any:
        kwargs = await self._arguments(
            recipe.factory,
            path,
            lambda wanted: self._check_order(key, recipe, wanted),
        )
        built = recipe.factory(**kwargs)
        if inspect.isawaitable(built):
            built = await built
        if isinstance(built, AbstractAsyncContextManager):
            built = await stack.enter_async_context(built)
        return built

    async def _arguments(self, factory: Any, path, check=None) -> dict[str, Any]:
        """``factory``'s parameters of a registered type, resolved; any other
        parameter must have a default."""
        kwargs = {}
        for parameter in _parameters(factory):
            wanted = _key_of(parameter.annotation)
            if self.knows(wanted):
                if check is not None:
                    check(wanted)
                kwargs[parameter.name] = await self.resolve(wanted, path)
            elif parameter.default is parameter.empty and parameter.kind not in (
                parameter.VAR_POSITIONAL,
                parameter.VAR_KEYWORD,
            ):
                raise TypeError(
                    f"{name_of(factory)} needs {parameter.name!r}, "
                    "which has no registered type and no default"
                )
        return kwargs

    def build_now(self, factory: Any, path: tuple[Any, ...] = ()) -> Any:
        """``factory`` called with its registered-type parameters, with no event loop.

        For code that is not async, such as adding a plugin. What a parameter needs
        must be a value, an override, a singleton already built, or a sync factory
        whose result needs no entering; anything else is a ``LookupError`` that says so,
        and an async factory is refused without being called. A singleton that a
        ``resolve`` is building is refused too, so it is never built twice.
        """
        kwargs = {}
        for parameter in _parameters(factory):
            wanted = _key_of(parameter.annotation)
            if self.knows(wanted):
                kwargs[parameter.name] = self._now(wanted, path)
            elif parameter.default is parameter.empty and parameter.kind not in (
                parameter.VAR_POSITIONAL,
                parameter.VAR_KEYWORD,
            ):
                raise TypeError(
                    f"{name_of(factory)} needs {parameter.name!r}, "
                    "which has no registered type and no default"
                )
        return factory(**kwargs)

    def _now(self, key: Any, path: tuple[Any, ...]) -> Any:
        if key in self.overrides:
            return self.overrides[key]
        if key in self.values:
            return self.values[key]
        if key in self.built:
            return self.built[key]
        if key in path:
            raise TypeError(
                " -> ".join(name_of(k) for k in (*path, key)) + " is a cycle"
            )
        recipe = self.recipes[key]
        if recipe.lifetime == SESSION:
            raise LookupError(
                f"{name_of(key)} is a {SESSION}: it resolves only in a call"
            )
        lock = self.locks.get(key)
        if recipe.lifetime == SINGLETON and lock is not None and lock.locked():
            raise LookupError(f"{name_of(key)} is being built: it can't be built twice")
        if _needs_the_loop(recipe.factory):
            raise LookupError(_LOOP.format(name_of(key)))
        built = self.build_now(recipe.factory, (*path, key))
        if inspect.iscoroutine(built):
            built.close()  # never awaited: say so by closing it, not by a warning
        if inspect.isawaitable(built) or isinstance(built, AbstractAsyncContextManager):
            raise LookupError(_LOOP.format(name_of(key)))
        if recipe.lifetime == SINGLETON:
            self.built[key] = built
        return built

    async def resolve_outside_call(self, key: Any) -> Any:
        """``key`` for code outside any call: only what lives until shutdown."""
        lifetime = self.lifetime_of(key)
        if lifetime in (TRANSIENT, SESSION):
            raise LookupError(
                f"{name_of(key)} is a {lifetime}: mcp.resolve() outside a call "
                "resolves only what lives until shutdown"
            )
        return await self.resolve(key)

    async def call(self, fn: Any) -> Any:
        """``fn`` called as a factory is: its registered-type parameters resolved."""

        def refuse_session(wanted: Any) -> None:
            if self.lifetime_of(wanted) == SESSION:  # no request, so no session value
                raise LookupError(
                    f"{name_of(wanted)} is a {SESSION}: it resolves only inside a call"
                )

        built = fn(**await self._arguments(fn, (), refuse_session))
        if inspect.isawaitable(built):
            built = await built
        return built

    def _check_order(self, key: Any, recipe: Recipe, wanted: Any) -> None:
        other = self.recipes.get(wanted)
        if other is None or wanted in self.overrides or wanted == recipe.by:
            return  # a value, an override or the session's own key: none expire
        if _RANK[other.lifetime] < _RANK[recipe.lifetime]:
            raise TypeError(
                f"{name_of(key)} is a {recipe.lifetime} and cannot depend on "
                f"{name_of(wanted)}, a {other.lifetime}: a longer lifetime never "
                "depends on a shorter one"
            )

    async def end_session(self, value: Any) -> None:
        for slot in [s for s in reversed(self.sessions) if s[1] == value]:
            await self.sessions.pop(slot).stack.aclose()

    async def aclose(self) -> None:
        """Every open session, then every singleton, each in reverse creation order."""
        try:
            for slot in reversed(list(self.sessions)):
                await self.sessions.pop(slot).stack.aclose()
        finally:
            stack, self.stack = self.stack, AsyncExitStack()
            self.built.clear()
            await stack.aclose()
