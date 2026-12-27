"""References in the config: the resolver, its two connections, and the secret that
reads through one (CFG-23 to CFG-28); and the ``file://`` read ``Connections.read``
makes (CON-10).

Private. It imports nothing of ``_config`` at its top, as ``_config`` imports it, and no
FastMCP (FAC-11).
"""

from __future__ import annotations

import functools
import os
import re
import stat
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, Self

from pydantic import SecretBytes, SecretStr
from pydantic import types as _pydantic_types

try:
    import fcntl
except ImportError:  # Windows has none
    fcntl = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from ._config import Source
    from ._connections import Connections

# A scheme and "://" at the start of a value (CFG-25).
SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")

# The prefixes the two built-in connections answer (CFG-26).
PREFIXES = ("env://", "file://")

_MASK = "**********"

# pydantic's JSON serializer for a secret calls get_secret_value() only to ask whether
# it is empty (CFG-27). Matched by its code object, so a rename upstream fails the test
# that dumps a referenced secret to JSON, rather than reading it.
_SERIALIZER_CODE = getattr(
    getattr(_pydantic_types, "_serialize_secret_field", None), "__code__", None
)


class _ReadFailed(Exception):
    """A read that failed. ``args[0]`` is the reason, naming the reference's rest and
    never the text. ``missing`` says it found nothing, or blank text, which a
    reference that may be missing excuses (CFG-28)."""

    def __init__(self, reason: str, *, missing: bool = True) -> None:
        super().__init__(reason)
        self.missing = missing


def _env(environ: Mapping[str, str], name: str) -> Callable[[], str]:
    def read() -> str:
        text = environ.get(name)
        if text is None or not text.strip():  # blank is unset (CFG-10)
            raise _ReadFailed(f"no env var {name}")
        return text

    return read


class _File:
    """One file's reader: one stat on each read, and a read again when the file the
    path leads to, through any link, has another inode, size or mtime (CFG-27)."""

    def __init__(self, rest: str, cwd: Path) -> None:
        self._rest = rest
        self._path = Path(rest) if rest.startswith("/") else cwd / rest
        self._lock = threading.Lock()
        self._stamp: tuple[int, int, int] | None = None
        self._text = ""

    def __call__(self) -> str:
        with self._lock:
            try:
                return self._read()
            except _ReadFailed:
                self._stamp = None
                self._text = ""
                raise

    def _read(self) -> str:
        try:
            if self._stamp is not None and _stamp(self._path.stat()) == self._stamp:
                return self._text
            # The stamp is the opened file's, so it always matches the text read.
            with self._path.open("rb") as file:
                stamp = _stamp(os.fstat(file.fileno()))
                data = file.read()
        except (OSError, ValueError):  # ValueError: a NUL in the path
            raise _ReadFailed(f"no file {self._rest}") from None
        text = _text(data, self._rest)
        self._stamp, self._text = stamp, text
        return text


def _stamp(stat: os.stat_result) -> tuple[int, int, int]:
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _text(data: bytes, rest: str) -> str:
    """A file's bytes as its text, decoded and stripped, as CFG-26 checks it."""
    try:
        text = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise _ReadFailed(f"no UTF-8 text in file {rest}") from None
    if not text:
        raise _ReadFailed(f"blank text in file {rest}")
    return text


# Read-only, and without waiting: a FIFO with no writer opens at once (CON-10). The
# rest keep the descriptor out of a child, a terminal from becoming the controlling
# one, and Windows from translating line ends. A flag a platform lacks is 0.
_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_NOCTTY", 0)
    | getattr(os, "O_BINARY", 0)
)


def _read_opened(
    rest: str, cwd: Path, judge: Callable[[str], None] | None = None
) -> str:
    """The text of the ``file://`` reference ``rest``, a path against ``cwd`` unless
    it starts with ``/``, read from one open file and never cached (CON-10). A file
    that isn't a regular one is refused before it is read, and ``judge``, when given,
    is called with ``file://`` and the open file's real path before it is read."""
    path = Path(rest) if rest.startswith("/") else cwd / rest
    try:
        fd = os.open(path, _OPEN_FLAGS)
    except (OSError, ValueError):  # ValueError: a NUL in the path
        raise _ReadFailed(f"no file {rest}") from None
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise _ReadFailed("not a regular file", missing=False)
        if judge is not None:
            judge("file://" + _real_path(fd, path, opened))
        chunks: list[bytes] = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
    except OSError:
        raise _ReadFailed(f"no file {rest}") from None
    finally:
        os.close(fd)
    return _text(b"".join(chunks), rest)


def _real_path(fd: int, path: Path, opened: os.stat_result) -> str:
    """The real path of the open file ``fd``, as the file itself names it, or, where
    it can't, ``path`` resolved again and leading to the same file (CON-10). Never
    the path looked up again where the file can name itself: two swaps on the way
    would get past that."""
    changed = _ReadFailed("the file changed while it was opened", missing=False)
    try:
        real = os.readlink(f"/proc/self/fd/{fd}")  # noqa: PTH115 - the descriptor's link; the tests patch os.readlink
    except OSError:
        pass  # no /proc
    else:
        # An unlinked file's link ends in " (deleted)", which fails closed.
        if real.endswith(" (deleted)") or not real.startswith("/"):
            raise changed
        return real
    get_path = getattr(fcntl, "F_GETPATH", None)  # macOS
    if get_path is not None:
        try:
            named = fcntl.fcntl(fd, get_path, bytes(1024))
        except OSError:
            raise changed from None
        real = os.fsdecode(named.split(b"\0", 1)[0])
        if not real.startswith("/"):
            raise changed
        return real
    # Narrows the window between the open and the rule, and doesn't close it.
    try:
        real = os.path.realpath(path, strict=True)
        now = Path(real).stat()
    except OSError:
        raise changed from None
    if (now.st_dev, now.st_ino) != (opened.st_dev, opened.st_ino):
        raise changed
    return real


class Resolver:
    """A load's connections, found by the longest prefix a reference starts with
    (CFG-23): ``env://`` reads ``environ``, ``file://`` a path against ``cwd``
    (CFG-26). ``connections`` are the server's, once it has made them (CON-6).
    """

    def __init__(self, environ: Mapping[str, str], cwd: Path) -> None:
        self._environ = environ
        self._cwd = cwd
        self.connections: Connections | None = None

    @property
    def prefixes(self) -> tuple[str, ...]:
        return PREFIXES

    def prefix_of(self, text: str) -> str | None:
        found = [prefix for prefix in self.prefixes if text.startswith(prefix)]
        return max(found, key=len, default=None)

    def reader(self, reference: str) -> Callable[[], str]:
        """A reader of ``reference``, raising ``_ReadFailed`` on each call that finds
        nothing. One whose prefix isn't ``env://`` or ``file://`` reads through the
        server's connections as they are at each call (CON-6)."""
        prefix = self.prefix_of(reference)
        if prefix is None:
            return functools.partial(self._read_held, reference)
        rest = reference[len(prefix) :]
        if prefix == "env://":
            return _env(self._environ, rest)
        return _File(rest, self._cwd)

    def _read_held(self, reference: str) -> str:
        """A held reference's text, through the connection that answers values at its
        prefix. Until one does, CFG-25's reason, which never names the reference, as it
        may be a password that starts with a scheme (CON-6); then the reason names it,
        masked (CFG-28)."""
        from ._config import _NO_CONNECTION, _userinfo_masked

        connections = self.connections
        if connections is not None:
            connection = connections.find(reference)
            if connection is not None and connection.provider is not None:
                try:
                    return connections._read(reference)
                except _ReadFailed as failed:
                    shown = _userinfo_masked(reference)
                    raise _ReadFailed(
                        f"{shown}: {failed.args[0]}", missing=failed.missing
                    ) from None
        prefixes = PREFIXES if connections is None else connections._prefixes
        raise _ReadFailed(
            _NO_CONNECTION.format(", ".join(map(_userinfo_masked, prefixes))),
            missing=False,
        )


class Held:
    """A reference a secret holds: it reads it, checks the text against the item's type,
    and keeps whether the last read failed (CFG-28).

    ``check`` raises ``ValueError`` with pydantic's message, never holding the text,
    when the type refuses it. ``missing`` says the last read found nothing.
    """

    def __init__(
        self,
        reference: str,
        path: str,
        item: str,
        source: Source,
        read: Callable[[], str],
        check: Callable[[str], None],
    ) -> None:
        self.reference = reference
        self.path = path
        self.item = item
        self.source = source
        self.failed = False
        self.missing = False
        # Whether the item says its reference may be missing (CFG-28).
        self.optional = False
        # While the load validates, what len() gives a reference held until the
        # start, unread: the least length its type admits (CON-6); else None.
        self.while_loading: int | None = None
        self._read = read
        self._check = check

    def read(self) -> str:
        """The text, or a ``ConfigError`` worded as the load's error, without its
        indent, the reference masked as the boot line masks a URL (CFG-28)."""
        from ._config import ConfigError, _userinfo_masked

        missing = False
        try:
            text = self._read()
        except _ReadFailed as failed:
            reason, missing = _userinfo_masked(failed.args[0]), failed.missing
        else:
            try:
                self._check(text)
            except ValueError as refused:
                reason = f"{_userinfo_masked(self.reference)}: {refused.args[0]}"
            else:
                self.failed = self.missing = False
                return text
        self.failed, self.missing = True, missing
        raise ConfigError(f"{self.path} ({self.source}): {reason}") from None


class _Referenced:
    """What a secret behind a reference does beside its read: nothing else reads but
    ``len()``, which gives 0 when the read fails (CFG-27). It holds no text of its
    own, and a copy is itself."""

    _held: Held
    _NAME: ClassVar[str]

    def get_secret_value(self) -> str | bytes:
        raise NotImplementedError

    def _display(self) -> str | bytes:
        raise NotImplementedError

    def __len__(self) -> int:
        from ._config import ConfigError

        if self._held.while_loading is not None:
            return self._held.while_loading
        try:
            return len(self.get_secret_value())
        except ConfigError:
            return 0

    def __bool__(self) -> bool:
        return True

    def __repr__(self) -> str:
        return f"{self._NAME}({self._display()!r})"

    def __str__(self) -> str:
        return str(self._display())

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self) and other._held is self._held

    def __hash__(self) -> int:
        return hash((type(self), self._held))

    def __copy__(self) -> Self:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        return self


class _ReferencedStr(_Referenced, SecretStr):
    """A ``SecretStr`` behind a reference: each ``get_secret_value()`` reads it."""

    _NAME = "SecretStr"

    def __init__(self, held: Held) -> None:
        super().__init__("")
        self._held = held

    def get_secret_value(self) -> str:
        if sys._getframe(1).f_code is _SERIALIZER_CODE:
            return "*"  # the JSON dump's mask, without a read
        return self._held.read()

    def _display(self) -> str:
        return _MASK


class _ReferencedBytes(_Referenced, SecretBytes):
    """A ``SecretBytes`` behind a reference: the trimmed text's UTF-8 bytes, read on
    each ``get_secret_value()``."""

    _NAME = "SecretBytes"

    def __init__(self, held: Held) -> None:
        super().__init__(b"")
        self._held = held

    def get_secret_value(self) -> bytes:
        if sys._getframe(1).f_code is _SERIALIZER_CODE:
            return b"*"  # the JSON dump's mask, without a read
        return self._held.read().encode()

    def _display(self) -> bytes:
        return _MASK.encode()


class _Ref(NamedTuple):
    """One reference a load resolved: the path below its leaf item (decision J), the
    leaf item's path, the reference as written, and what a secret holds of it, or
    ``None`` for a value read once. ``held_until_start`` says it wasn't read at load,
    as its prefix is a connection's the server registers (CON-6)."""

    path: str
    item: str
    reference: str
    held: Held | None
    held_until_start: bool = False


class References:
    """The record of a load's references (CFG-29): each reference as written, by its
    path, in item order and then position order, and the line the server logs once
    the start has checked them, masked, or ``None`` when the config holds none.
    ``unchecked_line`` is that line with each reference held until the start as
    ``***``, for a command that never serves (CLI-4)."""

    def __init__(
        self, refs: Sequence[_Ref], line: str | None, unchecked_line: str | None
    ) -> None:
        self.refs = tuple(refs)
        self.record: Mapping[str, str] = MappingProxyType(
            {ref.path: ref.reference for ref in self.refs}
        )
        self.line = line
        self.unchecked_line = unchecked_line

    def check(self) -> list[str]:
        """Read each reference held until the start once, in item order, and give the
        error line of each that fails; one that may be missing and finds nothing gives
        none (CON-6, CFG-28). It reads, so it runs off the event loop."""
        from ._config import ConfigError

        lines: list[str] = []
        for ref in self.refs:
            if not ref.held_until_start or ref.held is None:
                continue
            try:
                ref.held.read()
            except ConfigError as exc:
                if not (ref.held.missing and ref.held.optional):
                    lines.append(f"  {exc}")
        return lines

    def health(
        self, connections: Sequence[str], registered: bool
    ) -> dict[str, Any] | None:
        """``/health``'s ``config`` (HLT-11): every registered prefix in
        ``connections``, masked, and how many references whose last read failed each
        item holds, in item order. ``None`` when the config holds no reference and the
        server has ``registered`` no connection of its own. It reads nothing: each
        ``Held`` keeps its last outcome."""
        from ._config import _userinfo_masked

        if not self.refs and not registered:
            return None
        failed: dict[str, int] = {}
        for ref in self.refs:
            if ref.held is not None and ref.held.failed:
                failed[ref.item] = failed.get(ref.item, 0) + 1
        return {
            "connections": [_userinfo_masked(p) for p in connections],
            "failed": failed,
        }
