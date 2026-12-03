"""Entry-point groups: interfaces that installed distributions implement.

A distribution names an implementation in a ``pyproject.toml`` entry-point group, and a
server picks one by name, from a URL's scheme or a config entry's ``kind``. ``Group``
reads the metadata and imports on demand; the container builds what it returns. This
module imports no FastMCP.
"""

from __future__ import annotations

from importlib import metadata
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Generic,
    Literal,
    NoReturn,
    TypeVar,
    Union,
    get_args,
    get_origin,
)

if TYPE_CHECKING:
    from .container import Container

__all__ = ["Group", "Implementations"]

B = TypeVar("B")

_LIFETIMES = ("singleton", "transient")


def _dist(point: metadata.EntryPoint) -> str:
    return point.dist.name if point.dist else "an unknown distribution"


class Group:
    """One entry-point group: its names, and the implementations behind them."""

    def __init__(
        self,
        name: str,
        *,
        base: type | None = None,
        name_attr: str | None = None,
        scheme_attr: str | None = None,
        lifetime: str = "singleton",
        required: bool = False,
        distribution: str | None = None,
    ) -> None:
        if lifetime not in _LIFETIMES:
            raise ValueError(
                f"lifetime is 'singleton' or 'transient', not {lifetime!r}"
            )
        self.name = name
        self.base = base
        self.name_attr = name_attr
        self.scheme_attr = scheme_attr
        self.lifetime = lifetime
        self.required = required
        self.distribution = distribution
        self._points: dict[str, metadata.EntryPoint] | None = None
        self._added: dict[str, list[Addition]] = {}  # per name, the live stack
        self._loaded: dict[str, Any] = {}
        self._unions: dict[tuple[str, str], Any] = {}

    def _read(self) -> dict[str, metadata.EntryPoint]:
        """The group's entry points by name, read from the metadata once."""
        if self._points is None:
            points: dict[str, metadata.EntryPoint] = {}
            found = list(metadata.entry_points(group=self.name))
            for point in found:
                if point.name in points:
                    self._fail(
                        TypeError,
                        point.name,
                        f"{_dist(points[point.name])} and {_dist(point)}",
                        "is registered by two distributions",
                        installed=[p.name for p in found],
                    )
                points[point.name] = point
            if self.required and not points:
                own = "this server's distribution"
                # Raised before _points is set, so every read raises, not the first.
                raise RuntimeError(
                    f"{self.name}: no implementations are installed; install "
                    f"{self.distribution or own} "
                    "(pip install -e . in a checkout)"
                )
            self._points = points
        return self._points

    @property
    def names(self) -> tuple[str, ...]:
        """The names installed and added, sorted. Imports nothing."""
        return tuple(sorted({*self._read(), *self._added}))

    def get(self, name: str) -> Any:
        """Imports, checks and returns one implementation; each is imported once."""
        if name in self._added:
            return self._added[name][-1].implementation
        if name in self._loaded:
            return self._loaded[name]
        point = self._read().get(name)
        if point is None:
            self._fail(LookupError, name, None, "is not installed")
        try:
            obj = point.load()
        except Exception as error:  # noqa: BLE001 - reported with its cause
            self._fail(ImportError, name, _dist(point), "failed to import", cause=error)
        self._loaded[name] = self._check(name, obj, _dist(point))
        return self._loaded[name]

    def discover(self) -> dict[str, Any]:
        """Every implementation by name, in name order."""
        return {name: self.get(name) for name in self.names}

    @property
    def schemes(self) -> tuple[str, ...]:
        """The names and the ``scheme_attr`` schemes, sorted; an implementation that
        won't import adds none."""
        found = set(self.names)
        for name in self.names:
            try:
                found.update(self._listed(self.get(name)))
            except (ImportError, TypeError):
                continue
        return tuple(sorted(found))

    def registered_by(self, implementation: Any) -> str:
        """The distribution that registers ``implementation``, for a message."""
        for point in self._read().values():
            if point.value.partition(":")[0] == getattr(
                implementation, "__module__", ""
            ):
                return f"registered by {_dist(point)}"
        return "an added implementation"

    def _listed(self, implementation: Any) -> list[str]:
        schemes = getattr(implementation, self.scheme_attr or "", ())
        return [
            s.lower() for s in ((schemes,) if isinstance(schemes, str) else schemes)
        ]

    def for_url(self, url: str) -> Any:
        """The implementation named by the URL's scheme, or listed by scheme_attr.

        A scan for a listed scheme goes past an implementation that won't import: it
        is named in the error only when nothing matches.
        """
        scheme = url.partition("://")[0].lower() if "://" in url else ""
        if scheme in self.names:
            return self.get(scheme)
        broken: list[tuple[str, Exception]] = []
        if self.scheme_attr:
            for name in self.names:
                try:
                    implementation = self.get(name)
                except (ImportError, TypeError) as error:
                    broken.append((name, error))
                    continue
                if scheme in self._listed(implementation):
                    return implementation
        detail = "is not an installed scheme"
        if broken:
            points = self._read()
            skipped = ", ".join(
                f"{name!r}"
                + (f" (registered by {_dist(points[name])})" if name in points else "")
                for name, _ in broken
            )
            detail += f"; these did not import: {skipped}"
        return self._fail(
            LookupError,
            scheme,
            None,
            detail,
            cause=broken[0][1] if len(broken) == 1 else None,
        )

    def union(self, attr: str, *, discriminator: str) -> Any:
        """The type a config field takes: each implementation's ``attr`` model.

        Imports every implementation. It is fixed when first taken, so an addition made
        later changes ``names`` but not what a config typed by it validates.
        """
        key = (attr, discriminator)
        if key not in self._unions:
            self._unions[key] = self._union(attr, discriminator)
        return self._unions[key]

    def _union(self, attr: str, discriminator: str) -> Any:
        models = []
        for name, implementation in self.discover().items():
            model = getattr(implementation, attr, None)
            label = getattr(model, "__name__", repr(model))
            field = getattr(model, "model_fields", {}).get(discriminator)
            narrowed = field is not None and (
                get_origin(field.annotation) is Literal
                and get_args(field.annotation) == (name,)
            )
            if not narrowed:
                self._fail(
                    TypeError,
                    name,
                    None,
                    f"has config {label}, whose {discriminator!r} is not "
                    f"Literal[{name!r}]",
                )
            models.append(model)
        if not models:
            raise TypeError(
                f"{self.name}: no implementations to type a union of {attr!r}"
            )
        if len(models) == 1:
            return models[0]
        from pydantic import Field

        return Annotated[Union[tuple(models)], Field(discriminator=discriminator)]  # noqa: UP007

    def add(self, name: str, implementation: Any, *, replace: bool = False) -> Addition:
        """Adds an implementation under ``name`` without a distribution, for tests."""
        self._check(name, implementation, "an addition")
        if name in self.names and not replace:
            self._fail(ValueError, name, None, "is already installed or added")
        addition = Addition(self, name, implementation)
        self._added.setdefault(name, []).append(addition)
        return addition

    def _check(self, name: str, obj: Any, source: str) -> Any:
        if self.base is not None and not (
            isinstance(obj, type) and issubclass(obj, self.base)
        ):
            self._fail(
                TypeError, name, source, f"is not a subclass of {self.base.__name__}"
            )
        if self.name_attr and getattr(obj, self.name_attr, None) != name:
            self._fail(
                TypeError,
                name,
                source,
                f"has {self.name_attr!r} = {getattr(obj, self.name_attr, None)!r}, "
                f"which is not its entry name",
            )
        return obj

    def _fail(
        self,
        kind: type[Exception],
        name: str,
        source: str | None,
        detail: str,
        *,
        installed: list[str] | None = None,
        cause: BaseException | None = None,
    ) -> NoReturn:
        # Read _points and _added directly: _read may be what is failing.
        names = sorted({*(self._points or {}), *self._added, *(installed or ())})
        by = f" (registered by {source})" if source else ""
        listed = ", ".join(names) or "none"
        message = f"{self.name}: {name!r} {detail}{by}; installed: {listed}"
        raise kind(message) from cause


class Addition:
    """What ``Group.add`` returns: ``remove()`` or leaving a ``with`` takes it away."""

    def __init__(self, group: Group, name: str, implementation: Any) -> None:
        self._group = group
        self._name = name
        self.implementation = implementation

    def remove(self) -> None:
        """Takes this addition out; the name then reads as the newest one left, else the
        installed entry. Removing twice does nothing."""
        stack = self._group._added.get(self._name, [])
        if self in stack:
            stack.remove(self)
            if not stack:
                del self._group._added[self._name]

    def __enter__(self) -> Addition:
        return self

    def __exit__(self, *exc: object) -> None:
        self.remove()


class Implementations(Generic[B]):
    """What a parameter annotated ``Implementations[Base]`` is given.

    A group's names, and a ``load`` that builds one through the container.
    """

    def __init__(self, group: Group, container: Container) -> None:
        self._group = group
        self._container = container

    @property
    def names(self) -> tuple[str, ...]:
        """The names in the group, sorted."""
        return self._group.names

    async def load(self, name: str) -> B:
        """The implementation named ``name``, built with its class as the key.

        Only names in the group are answered; any other is a ``LookupError``.
        """
        return await self._build(name, self._group.get(name))

    async def load_url(self, url: str) -> B:
        """The implementation the URL's scheme names (``Group.for_url``), built."""
        cls = self._group.for_url(url)
        return await self._build(getattr(cls, "__name__", repr(cls)), cls)

    async def _build(self, name: str, cls: Any) -> B:
        from .container import SINGLETON, TRANSIENT, Recipe

        if not self._container.knows(cls):
            lifetime = SINGLETON if self._group.lifetime == "singleton" else TRANSIENT
            self._container.register(cls, Recipe(cls, lifetime))
        try:
            return await self._container.resolve(cls)
        except TypeError as error:  # a lifetime clash, or a parameter nobody provides
            raise TypeError(
                f"{self._group.name} is a {self._group.lifetime} group: {error}"
                f" ({self._group.registered_by(cls)})"
            ) from error
