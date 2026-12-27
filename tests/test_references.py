"""A config reference's resolver, and the secret that reads through it (CFG-26 to CFG-28)."""

from __future__ import annotations

import copy
import os
import threading
from pathlib import Path
from typing import Annotated

import pytest
from pydantic import BaseModel, ConfigDict, SecretBytes, SecretStr, ValidationError
from pydantic import Field as PydanticField

from kubed.mcp._config import ConfigError, Source
from kubed.mcp._references import (
    Held,
    Resolver,
    _ReadFailed,
    _ReferencedBytes,
    _ReferencedStr,
)

# --- The resolver (CFG-26) --------------------------------------------------------


def test_env_reads_the_mapping_it_was_given(tmp_path, monkeypatch):
    environ = {"TOKEN_A": "a b "}
    read = Resolver(environ, tmp_path).reader("env://TOKEN_A")
    assert read() == "a b "
    environ["TOKEN_A"] = "c"
    assert read() == "c"

    monkeypatch.setenv("TOKEN_B", "from os")
    with pytest.raises(_ReadFailed, match=r"^no env var TOKEN_B$"):
        Resolver(environ, tmp_path).reader("env://TOKEN_B")()


def test_a_blank_env_var_finds_nothing(tmp_path):
    read = Resolver({"TOKEN_A": "  "}, tmp_path).reader("env://TOKEN_A")
    with pytest.raises(_ReadFailed, match=r"^no env var TOKEN_A$"):
        read()


def test_a_file_is_read_trimmed(tmp_path, monkeypatch):
    (tmp_path / "rel").mkdir()
    (tmp_path / "rel" / "tok").write_text("tok\n")
    resolver = Resolver({}, tmp_path)
    absolute = resolver.reader(f"file://{tmp_path}/rel/tok")
    relative = resolver.reader("file://rel/tok")
    assert absolute() == "tok"
    assert relative() == "tok"
    monkeypatch.chdir(tmp_path / "rel")
    assert relative() == "tok"


@pytest.mark.parametrize(
    "trouble", ["missing", "directory", "unreadable", "a NUL", "not UTF-8", "blank"]
)
def test_a_file_that_finds_nothing(tmp_path, trouble):
    path = tmp_path / "t"
    reason = f"no file {path}"
    if trouble == "directory":
        path.mkdir()
    elif trouble == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads a file of mode 000")
        path.write_text("secret-marker")
        path.chmod(0)
    elif trouble == "a NUL":
        path = tmp_path / "t\0x"
        reason = f"no file {path}"
    elif trouble == "not UTF-8":
        path.write_bytes(b"\xffsecret-marker")
        reason = f"no UTF-8 text in file {path}"
    elif trouble == "blank":
        path.write_text(" \n")
        reason = f"blank text in file {path}"
    with pytest.raises(_ReadFailed) as caught:
        Resolver({}, tmp_path).reader(f"file://{path}")()
    assert caught.value.args == (reason,)


def _swap(path: Path, text: str) -> None:
    """Replace ``path`` by a new file of ``text``: another inode, under the same name."""
    new = path.with_name(path.name + ".new")
    new.write_text(text)
    new.replace(path)


def test_a_changed_file_is_read_again(tmp_path):
    path = tmp_path / "t"
    path.write_text("one")
    read = Resolver({}, tmp_path).reader(f"file://{path}")
    assert read() == "one"

    path.write_text("three")  # another size
    assert read() == "three"

    before = path.stat()
    path.write_text("fours")  # in place, the same size and inode, a later mtime
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    assert read() == "fours"

    stamp = path.stat()
    _swap(path, "fives")  # a new inode, the same size and mtime
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert read() == "fives"

    path.unlink()
    with pytest.raises(_ReadFailed, match=r"^no file "):
        read()


def test_a_swapped_symlink_is_followed(tmp_path):
    # A Kubernetes Secret volume: the name is a link into a directory the kubelet swaps.
    for name, text in (("a", "first"), ("b", "second")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "t").write_text(text)
    (tmp_path / "data").symlink_to("a")
    (tmp_path / "t").symlink_to("data/t")
    read = Resolver({}, tmp_path).reader("file://t")
    assert read() == "first"
    (tmp_path / "data.new").symlink_to("b")
    (tmp_path / "data.new").replace(tmp_path / "data")
    assert read() == "second"


def test_reads_from_threads_each_get_one_read(tmp_path):
    path = tmp_path / "t"
    texts = ("short", "a much longer text than the other one")
    path.write_text(texts[0])
    read = Resolver({}, tmp_path).reader(f"file://{path}")
    stop = threading.Event()
    seen: list[str] = []

    def swap() -> None:
        i = 0
        while not stop.is_set():
            i += 1
            _swap(path, texts[i % 2])

    def reads() -> None:
        seen.extend(read() for _ in range(300))

    swapper = threading.Thread(target=swap)
    swapper.start()
    readers = [threading.Thread(target=reads) for _ in range(8)]
    for thread in readers:
        thread.start()
    for thread in readers:
        thread.join()
    stop.set()
    swapper.join()
    assert len(seen) == 2400
    assert set(seen) <= set(texts)


def test_the_longest_prefix_wins(tmp_path):
    resolver = Resolver({}, tmp_path)
    assert resolver.prefixes == ("env://", "file://")
    assert resolver.prefix_of("env://X") == "env://"
    assert resolver.prefix_of("vault://x") is None
    assert resolver.prefix_of(" env://X") is None
    # Read through the server's connections, at each call (CON-6).
    with pytest.raises(_ReadFailed, match=r"^no connection answers this value's"):
        resolver.reader("vault://x")()


# --- The referenced secret (CFG-27, CFG-28) ---------------------------------------

_SOURCE = Source("file", "/etc/kb.yaml")


class _Counting:
    """A reader that counts its calls and gives ``text`` as it stands."""

    def __init__(self, text: str = "s3cret") -> None:
        self.text = text
        self.calls = 0
        self.fails: str | None = None

    def __call__(self) -> str:
        self.calls += 1
        if self.fails is not None:
            raise _ReadFailed(self.fails)
        return self.text


def _held(reader: _Counting, check=lambda text: None) -> Held:
    return Held("file:///run/t", "auth.token", "auth.token", _SOURCE, reader, check)


def test_a_referenced_secret_reads_on_each_get_secret_value():
    reader = _Counting("one")
    secret = _ReferencedStr(_held(reader))
    assert secret.get_secret_value() == "one"
    reader.text = "two"
    assert secret.get_secret_value() == "two"
    assert reader.calls == 2
    assert _ReferencedBytes(_held(_Counting("é"))).get_secret_value() == "é".encode()


class _Holder(BaseModel):
    model_config = ConfigDict(frozen=True)
    plain: SecretStr
    maybe: SecretStr | None = None
    either: str | SecretStr = ""
    many: list[SecretStr] = []
    raw: SecretBytes | None = None


def test_nothing_but_a_read_reads():
    reader = _Counting()
    m = _Holder(
        plain=_ReferencedStr(_held(reader)),
        maybe=_ReferencedStr(_held(reader)),
        either=_ReferencedStr(_held(reader)),
        many=[_ReferencedStr(_held(reader))],
        raw=_ReferencedBytes(_held(reader)),
    )
    secrets = (m.plain, m.maybe, m.either, m.many[0], m.raw)

    assert repr(m.plain) == "SecretStr('**********')"
    assert str(m.plain) == "**********"
    assert repr(m.raw) == "SecretBytes(b'**********')"
    assert "s3cret" not in repr(m)
    assert all(bool(s) for s in secrets)
    assert m.model_dump()["plain"] is m.plain
    assert m.model_dump(mode="json") == {
        "plain": "**********",
        "maybe": "**********",
        "either": "**********",
        "many": ["**********"],
        "raw": "**********",
    }
    assert '"plain":"**********"' in m.model_dump_json()
    assert m.plain == m.plain
    assert m.plain != m.maybe
    assert SecretStr("s3cret") != m.plain
    assert hash(m.plain) == hash(m.plain)
    assert copy.deepcopy(m).plain is m.plain
    assert m.model_copy().plain is m.plain
    again = _Holder.model_validate(m.model_dump())
    assert (again.plain, again.maybe, again.either, again.many[0], again.raw) == secrets
    assert all(
        a is b
        for a, b in zip(
            (again.plain, again.maybe, again.either, again.many[0], again.raw),
            secrets,
            strict=True,
        )
    )
    # pydantic's JSON serializer calls get_secret_value() itself; if an upgrade moves that
    # call, the dump above reads, and this fails.
    assert reader.calls == 0


def test_a_length_constraint_reads():
    class Strong(BaseModel):
        key: Annotated[SecretStr, PydanticField(min_length=8)]

    Strong(key=_ReferencedStr(_held(_Counting("12345678"))))
    with pytest.raises(ValidationError):
        Strong(key=_ReferencedStr(_held(_Counting("123"))))
    failing = _Counting()
    failing.fails = "no file /run/t"
    assert len(_ReferencedStr(_held(failing))) == 0


def test_a_failed_read_raises_config_error_and_is_kept():
    reader = _Counting("found")
    reader.fails = "no file /run/t"
    held = _held(reader)
    secret = _ReferencedStr(held)
    with pytest.raises(ConfigError) as caught:
        secret.get_secret_value()
    assert str(caught.value) == "auth.token (file /etc/kb.yaml): no file /run/t"
    assert caught.value.__cause__ is None
    assert held.failed is True
    reader.fails = None
    assert secret.get_secret_value() == "found"
    assert held.failed is False

    def refuse(text: str) -> None:
        raise ValueError("String should have at least 8 characters")

    with pytest.raises(ConfigError) as caught:
        _ReferencedStr(_held(_Counting("found"), refuse)).get_secret_value()
    assert str(caught.value) == (
        "auth.token (file /etc/kb.yaml): file:///run/t: String should have at least 8 characters"
    )
    assert "found" not in str(caught.value)
