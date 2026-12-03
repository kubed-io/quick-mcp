"""Entry-point groups: interfaces that installed distributions implement.

A distribution names an implementation in a ``pyproject.toml`` entry-point group, and a
server picks one by name, from a URL's scheme or a config entry's ``kind``. ``Group``
reads the metadata and imports on demand; the container builds what it returns. This
module imports no FastMCP.
"""

from __future__ import annotations

from importlib import metadata
from typing import Any, NoReturn

__all__ = ["Group"]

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
        self._points: dict[str, metadata.EntryPoint] | None = None
        self._added: dict[str, Any] = {}
        self._loaded: dict[str, Any] = {}

    def _read(self) -> dict[str, metadata.EntryPoint]:
        """The group's entry points by name, read from the metadata once."""
        if self._points is None:
            points: dict[str, metadata.EntryPoint] = {}
            for point in metadata.entry_points(group=self.name):
                if point.name in points:
                    self._fail(
                        TypeError,
                        point.name,
                        f"{_dist(points[point.name])} and {_dist(point)}",
                        "is registered by two distributions",
                    )
                points[point.name] = point
            self._points = points
            if self.required and not points:
                raise RuntimeError(
                    f"{self.name}: no implementations are installed; install this "
                    "server's distribution (pip install -e . in a checkout)"
                )
        return self._points

    @property
    def names(self) -> tuple[str, ...]:
        """The names installed and added, sorted. Imports nothing."""
        return tuple(sorted({*self._read(), *self._added}))

    def get(self, name: str) -> Any:
        """Imports, checks and returns one implementation; each is imported once."""
        if name in self._added:
            return self._added[name]
        if name in self._loaded:
            return self._loaded[name]
        point = self._read().get(name)
        if point is None:
            self._fail(LookupError, name, "no distribution", "is not installed")
        try:
            obj = point.load()
        except Exception as error:  # noqa: BLE001 - reported with its cause
            self._fail(ImportError, name, _dist(point), "failed to import", cause=error)
        self._loaded[name] = self._check(name, obj, _dist(point))
        return self._loaded[name]

    def discover(self) -> dict[str, Any]:
        """Every implementation by name, in name order."""
        return {name: self.get(name) for name in self.names}

    def for_url(self, url: str) -> Any:
        """The implementation named by the URL's scheme, or listed by scheme_attr."""
        scheme = url.partition("://")[0].lower() if "://" in url else ""
        if scheme in self.names:
            return self.get(scheme)
        if self.scheme_attr:
            for implementation in self.discover().values():
                if scheme in getattr(implementation, self.scheme_attr, ()):
                    return implementation
        return self._fail(
            LookupError, scheme, "no distribution", "is not an installed scheme"
        )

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
        source: str,
        detail: str,
        *,
        cause: BaseException | None = None,
    ) -> NoReturn:
        # Read _points and _added directly: _read may be what is failing.
        installed = ", ".join(sorted({*(self._points or {}), *self._added})) or "none"
        message = (
            f"{self.name}: {name!r} {detail} (registered by {source}); "
            f"installed: {installed}"
        )
        raise kind(message) from cause
