"""References in the file, env vars and flags (CFG-23 to CFG-28)."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Annotated, Literal

import pytest
from pydantic import BaseModel, ConfigDict, Secret, SecretBytes, SecretStr
from pydantic import Field as PydanticField
from test_connections import Vault

from kubed.mcp import Component, ConfigError, TelemetrySettings, load_config
from kubed.mcp._config import Config, Field, config
from kubed.mcp._connections import PROVIDERS

pytestmark = pytest.mark.unit

# CFG-25's reason, decision L of #272's plan.
NO_CONNECTION = (
    "no connection answers this value's prefix; the prefixes are env://, file://"
)


class Backend(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    password: SecretStr


@config()
class Grid(Config):
    token: SecretStr | None = Field(None, env="GRID_TOKEN", arg="--grid-token")
    tokens: list[SecretStr] = Field(default_factory=list, env="GRID_TOKENS")
    raw: SecretBytes | None = Field(None, env="GRID_RAW")
    pin: Secret[int] | None = Field(None, env="GRID_PIN")
    user: str | SecretStr | None = Field(None, env="GRID_USER")
    grid_url: str = Field("", env="GRID_GRID_URL")
    name: str = Field("", env="GRID_NAME", references=True)
    port: int = Field(0, env="GRID_PORT", references=True)
    code: str = Field("0", env="GRID_CODE", references=True, pattern=r"^\d+$")
    strong: Annotated[SecretStr, PydanticField(min_length=8)] | None = Field(
        None, env="GRID_STRONG"
    )
    backends: list[Backend] = Field(default_factory=list, env="GRID_BACKENDS")
    keys: dict[str, SecretStr] = Field(default_factory=dict, env="GRID_KEYS")
    hosts: Secret[list[str]] | None = Field(None, env="GRID_HOSTS")


@pytest.fixture
def cfg(tmp_path):
    """Writes the config file and gives its path."""

    def write(text: str) -> Path:
        path = tmp_path / "grid.yaml"
        path.write_text(text)
        return path

    return write


def load(path: Path | None = None, argv: list[str] | None = None, **environ: str):
    if path is not None:
        environ["CONFIG_FILE"] = str(path)
    return load_config(sections=[Grid], environ=environ, argv=argv)


def refused(path: Path | None = None, argv: list[str] | None = None, **environ):
    with pytest.raises(ConfigError) as caught:
        load(path, argv, **environ)
    return str(caught.value)


@pytest.mark.parametrize("via", ["file", "env", "arg"])
def test_a_secret_follows_a_reference_from_each_source(tmp_path, cfg, via):
    secret = tmp_path / "t"
    secret.write_text("one\n")
    reference = f"file://{secret}"
    if via == "file":
        loaded = load(cfg(f"token: {reference}\n"))
        source = f"file {tmp_path / 'grid.yaml'}"
    elif via == "env":
        loaded = load(GRID_TOKEN=reference)
        source = "env GRID_TOKEN"
    else:
        loaded = load(argv=[f"--grid-token={reference}"])
        source = "arg --grid-token"
    token = loaded.config.token
    assert token.get_secret_value() == "one"
    secret.write_text("two\n")
    assert token.get_secret_value() == "two"
    assert str(loaded.sources["token"]) == source


def test_env_reads_the_load_environ(monkeypatch):
    loaded = load(GRID_TOKEN="env://SRC", SRC="s3")
    assert loaded.config.token.get_secret_value() == "s3"
    monkeypatch.setenv("SRC", "from os")
    assert refused(GRID_TOKEN="env://SRC") == (
        "the config did not load:\n  token (env GRID_TOKEN): no env var SRC"
    )


def test_each_element_of_a_list_may_be_a_reference(tmp_path, cfg):
    (tmp_path / "a").write_text("from a")
    loaded = load(cfg(f"tokens: [file://{tmp_path}/a, plain]\n"))
    assert [t.get_secret_value() for t in loaded.config.tokens] == ["from a", "plain"]


def test_a_plain_item_doesnt_follow(cfg):
    assert (
        load(cfg("grid_url: file://srv/share\n")).config.grid_url == "file://srv/share"
    )


def test_a_plain_item_that_follows_is_read_once():
    environ = {"GRID_NAME": "env://N", "GRID_PORT": "env://P", "N": "grid", "P": "9000"}
    loaded = load_config(sections=[Grid], environ=environ)
    environ.update(N="other", P="1")
    assert (loaded.config.name, loaded.config.port) == ("grid", 9000)
    assert refused(GRID_PORT="env://P", P="x") == (
        "the config did not load:\n  port (env GRID_PORT): env://P: Input should be a "
        "valid integer, unable to parse string as an integer"
    )


def test_secret_t_is_read_once(tmp_path, cfg):
    pin = tmp_path / "pin"
    pin.write_text("42\n")
    loaded = load(cfg(f"pin: file://{pin}\n"))
    pin.write_text("43\n")
    assert loaded.config.pin.get_secret_value() == 42
    path = cfg("pin: abc://x\n")
    assert (
        refused(path)
        == f"the config did not load:\n  pin (file {path}): {NO_CONNECTION}"
    )


def test_a_union_follows_only_a_registered_prefix():
    user = load(GRID_USER="env://U", U="kb").config.user
    assert isinstance(user, SecretStr) and user.get_secret_value() == "kb"
    assert load(GRID_USER="vault://x").config.user == "vault://x"


@pytest.mark.parametrize(
    "where, line, secret",
    [
        ("token: abc://x\n", "token", lambda c: c.token),
        ("tokens: [plain, abc://x]\n", "tokens[1]", lambda c: c.tokens[1]),
        ("raw: abc://x\n", "raw", lambda c: c.raw),
    ],
)
def test_another_prefix_is_held_at_load(cfg, where, line, secret):
    path = cfg(where)
    loaded = load(path)
    assert loaded.references == {line: "abc://x"}
    held = secret(loaded.config)
    with pytest.raises(ConfigError) as caught:
        held.get_secret_value()
    # The value may be a password that starts with a scheme (CON-6).
    assert str(caught.value) == f"{line} (file {path}): {NO_CONNECTION}"
    assert "abc" not in str(caught.value)
    assert len(held) == 0


class OffLoop(Vault):
    """test_connections' ``Vault``, which fails a read made on an event loop (CON-6)."""

    def read(self, connection, url: str) -> str:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return super().read(connection, url)
        raise AssertionError("read on the event loop")


@pytest.fixture
def vault():
    """``OffLoop`` as ``vault``, in the group."""
    for kept in (Vault.ANSWERS, Vault.BUILT, Vault.READS):
        kept.clear()
    with PROVIDERS.add("vault", OffLoop):
        yield Vault


def _server(path: Path):
    from kubed.mcp import QuickMCP

    return QuickMCP("t", loaded=load(path))


def test_a_held_reference_reads_once_its_connection_is_registered(cfg, vault):
    mcp = _server(cfg("token: op://v/t\n"))
    mcp.add_connection("op://", settings=None, provider="vault")
    assert vault.BUILT == []
    vault.ANSWERS["op://v/t"] = "one"
    assert mcp.config.token.get_secret_value() == "one"
    vault.ANSWERS["op://v/t"] = "two"
    assert mcp.config.token.get_secret_value() == "two"
    assert len(vault.READS) == 2


def test_a_connection_without_a_provider_answers_no_value(cfg):
    path = cfg("token: op://v/t\n")
    mcp = _server(path)
    mcp.add_connection("op://", settings=None)
    mcp.add_connection("https://user:pw@flows.example.com/", settings=None)
    with pytest.raises(ConfigError) as caught:
        mcp.config.token.get_secret_value()
    assert str(caught.value) == (
        f"token (file {path}): no connection answers this value's prefix; the "
        "prefixes are env://, file://, op://, https://***@flows.example.com/"
    )


def test_a_held_reference_names_itself_once_a_connection_answers(cfg, vault):
    path = cfg("strong: op://v/s\n")
    mcp = _server(path)
    mcp.add_connection("op://", settings=None, provider="vault")
    strong = mcp.config.strong
    vault.ANSWERS["op://v/s"] = "short"
    with pytest.raises(ConfigError) as caught:
        strong.get_secret_value()
    assert str(caught.value) == (
        f"strong (file {path}): op://v/s: Value should have at least 8 items after "
        "validation, not 5"
    )
    vault.ANSWERS["op://v/s"] = LookupError("MARK")
    with pytest.raises(ConfigError) as caught:
        strong.get_secret_value()
    assert str(caught.value) == f"strong (file {path}): op://v/s: nothing found"


def test_a_reference_inside_a_longer_string_is_kept(cfg):
    loaded = load(cfg("token: x env://A\nname: prefix-file:///t\n"))
    assert loaded.config.token.get_secret_value() == "x env://A"
    assert loaded.config.name == "prefix-file:///t"


def test_a_reference_deep_in_a_list(tmp_path, cfg):
    path = cfg(
        f"backends: [{{url: u, password: file://{tmp_path}/missing}}]\n"
        "keys: {github: env://NOPE}\n"
    )
    assert refused(path) == (
        "the config did not load:\n"
        f"  backends[0].password (file {path}): no file {tmp_path}/missing\n"
        f"  keys.github (file {path}): no env var NOPE"
    )


class Dav(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["dav"]
    password: SecretStr


class Bucket(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["bucket"]
    password: SecretStr | None = None


class Ftp(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["ftp"]
    password: str = ""


@config()
class Stores(Config):
    model_config = ConfigDict(populate_by_name=True)
    stores: list[Annotated[Dav | Bucket, PydanticField(discriminator="kind")]] = Field(
        default_factory=list
    )
    either: list[SecretStr] | SecretStr | None = None
    mixed: list[Annotated[Dav | Ftp, PydanticField(discriminator="kind")]] = Field(
        default_factory=list
    )
    api_token: SecretStr | None = Field(None, validation_alias="api-token")


def _stores(path: Path, **environ: str):
    return load_config(sections=[Stores], environ={"CONFIG_FILE": str(path), **environ})


def test_each_model_of_a_union_follows_references(cfg):
    path = cfg(
        "stores: [{kind: dav, password: env://A}, {kind: bucket, password: env://B}]\n"
        "either: [env://A, plain]\n"
    )
    loaded = _stores(path, A="a", B="b")
    assert [s.password.get_secret_value() for s in loaded.config.stores] == ["a", "b"]
    assert [t.get_secret_value() for t in loaded.config.either] == ["a", "plain"]
    assert (
        _stores(cfg("either: env://B\n"), B="b").config.either.get_secret_value() == "b"
    )
    path = cfg("stores: [{kind: bucket, password: abc://x}]\neither: abc://x\n")
    held = _stores(path).config
    for secret, line in (
        (held.stores[0].password, "stores[0].password"),
        (held.either, "either"),
    ):
        with pytest.raises(ConfigError) as caught:
            secret.get_secret_value()
        assert str(caught.value) == f"{line} (file {path}): {NO_CONNECTION}"


def test_a_reference_where_a_unions_models_disagree_is_refused(cfg):
    path = cfg("mixed: [{kind: ftp, password: env://A}]\n")
    with pytest.raises(ConfigError) as caught:
        _stores(path, A="a")
    assert str(caught.value) == (
        "the config did not load:\n  mixed[0].password (file "
        f"{path}): the members of its union don't agree whether it follows references"
    )
    loaded = _stores(cfg("mixed: [{kind: ftp, password: plain}]\n"))
    assert loaded.config.mixed[0].password == "plain"


def test_a_reference_in_a_union_of_models_is_refused_in_code():
    given = {"stores": [Dav(kind="dav", password="env://A")]}
    with pytest.raises(ConfigError) as caught:
        load_config(sections=[Stores], config=given)
    assert str(caught.value) == (
        f"the config did not load:\n  stores[0].password (code): {IN_CODE}"
    )

    @config("dflt")
    class Dflt(Config):
        stores: list[Dav | Bucket] = Field(
            [Bucket(kind="bucket", password="file:///x")]
        )

    with pytest.raises(TypeError, match=r"^dflt\.stores\[0\]\.password: a default"):
        load_config(sections=[Dflt], environ={})


def test_a_field_written_by_its_name_is_recorded_by_its_key(cfg):
    loaded = _stores(cfg("api_token: env://A\n"), A="a")
    assert loaded.config.api_token.get_secret_value() == "a"
    assert loaded.references == {"api-token": "env://A"}


@pytest.mark.parametrize("trouble", ["not UTF-8", "a directory", "unreadable"])
def test_a_file_that_finds_nothing_stops_the_load(tmp_path, cfg, trouble):
    secret = tmp_path / "t"
    reason = f"no file {secret}"
    if trouble == "not UTF-8":
        secret.write_bytes(b"\xffMARKER")
        reason = f"no UTF-8 text in file {secret}"
    elif trouble == "a directory":
        secret.mkdir()
    else:
        if os.geteuid() == 0:
            pytest.skip("root reads a file of mode 000")
        secret.write_text("MARKER")
        secret.chmod(0)
    path = cfg(f"token: file://{secret}\n")
    error = refused(path)
    assert error == f"the config did not load:\n  token (file {path}): {reason}"
    assert "MARKER" not in error


def test_a_rotated_file_the_type_refuses_fails_the_read(tmp_path, cfg):
    secret = tmp_path / "s"
    secret.write_text("12345678")
    path = cfg(f"strong: file://{secret}\n")
    strong = load(path).config.strong
    assert strong.get_secret_value() == "12345678"
    secret.write_text("MRK")
    with pytest.raises(ConfigError) as caught:
        strong.get_secret_value()
    assert str(caught.value).startswith(f"strong (file {path}): file://{secret}: ")
    assert "MRK" not in str(caught.value)


@pytest.mark.parametrize("item", ["strong", "code"])
def test_a_refused_text_is_never_shown(tmp_path, cfg, item):
    secret = tmp_path / "s"
    secret.write_text("MRK")  # too short for strong, and no digits for code
    path = cfg(f"{item}: file://{secret}\n")
    error = refused(path)
    assert error.startswith(
        f"the config did not load:\n  {item} (file {path}): file://"
    )
    assert "MRK" not in error


def test_a_load_error_masks_the_reference(cfg):
    path = cfg("strong: file://user:pw@host/s\n")
    error = refused(path)
    assert (
        error == f"the config did not load:\n  strong (file {path}): no file ***@host/s"
    )
    assert ":pw@" not in error


def test_a_refused_text_masks_the_reference(tmp_path, cfg):
    folder = tmp_path / "user:pw@host"
    folder.mkdir()
    (folder / "s").write_text("12345678")
    strong = load(cfg(f"strong: file://{folder}/s\n")).config.strong
    (folder / "s").write_text("MRK")
    with pytest.raises(ConfigError) as caught:
        strong.get_secret_value()
    assert "***@host/s: " in str(caught.value)
    assert ":pw@" not in str(caught.value)
    (folder / "p").write_text("x")
    error = refused(cfg(f"port: file://{folder}/p\n"))
    assert "***@host/p: " in error
    assert ":pw@" not in error


def test_a_secret_of_a_collection_takes_no_reference(cfg):
    reason = "a Secret of a list, tuple, set or dict takes no reference"
    path = cfg("hosts: [a.example.com, file:///run/h]\n")
    assert refused(path) == (
        f"the config did not load:\n  hosts[1] (file {path}): {reason}"
    )
    path = cfg("hosts: env://H\n")
    assert refused(path, H='["a.example.com"]') == (
        f"the config did not load:\n  hosts (file {path}): {reason}"
    )
    hosts = load(cfg("hosts: [a.example.com, op://x]\n")).config.hosts
    assert hosts.get_secret_value() == ["a.example.com", "op://x"]


def test_every_failed_reference_is_reported_at_once(cfg):
    path = cfg("token: env://NOPE\n")
    error = refused(path, argv=["--nope"], GRID_RAW="env://NOTHING")
    assert error.splitlines()[1:] == [
        "  the arguments (arg --nope): no item takes this flag",
        f"  token (file {path}): no env var NOPE",
        "  raw (env GRID_RAW): no env var NOTHING",
    ]


def test_an_overridden_reference_is_never_read(cfg):
    loaded = load(cfg("token: file:///nowhere\n"), GRID_TOKEN="plain")
    assert loaded.config.token.get_secret_value() == "plain"


def test_a_reference_is_never_read_twice_as_a_reference(tmp_path, cfg):
    (tmp_path / "n").write_text("env://X\n")
    assert load(cfg(f"name: file://{tmp_path}/n\n"), X="no").config.name == "env://X"


# -- values given in code (CFG-24)

IN_CODE = (
    "a value given in code can't be a reference; write it in the config file, an env "
    "var or a flag"
)


@pytest.mark.parametrize(
    "given", [{"token": "file:///t"}, [Grid(token=SecretStr("env://X"))]]
)
def test_a_reference_in_code_is_refused(given):
    with pytest.raises(ConfigError) as caught:
        load_config(sections=[Grid], config=given)
    assert str(caught.value) == f"the config did not load:\n  token (code): {IN_CODE}"


@config("made")
class Made(Config):
    key: SecretStr = Field(default_factory=lambda: SecretStr("env://X"))


def test_a_factory_default_that_is_a_reference_is_refused():
    with pytest.raises(ConfigError) as caught:
        load_config(sections=[Made], environ={})
    assert (
        str(caught.value)
        == f"the config did not load:\n  made.key (default): {IN_CODE}"
    )


@config("telemetry")
class KeyedTelemetry(TelemetrySettings):
    key: SecretStr | None = None


def test_a_hook_section_holding_a_reference_is_refused():
    def given(_):
        return KeyedTelemetry(key=SecretStr("env://X"))

    with pytest.raises(ConfigError) as caught:
        load_config(
            sections=[Grid, KeyedTelemetry], environ={}, hooks={"telemetry": given}
        )
    assert str(caught.value) == (
        f"the config did not load:\n  telemetry.key (hook): {IN_CODE}"
    )

    def passed_on(loaded):
        return KeyedTelemetry(key=loaded.token)

    loaded = load_config(
        sections=[Grid, KeyedTelemetry],
        environ={"GRID_TOKEN": "env://T", "T": "t"},
        hooks={"telemetry": passed_on},
    )
    assert loaded.config.telemetry.key.get_secret_value() == "t"


# -- a reference that may be missing (CFG-28)


@config("maybe")
class Maybe(Config):
    token: SecretStr | None = Field(None, references="optional")
    tokens: list[SecretStr] = Field(default_factory=list, references="optional")
    user: str | SecretStr | None = Field(None, references="optional")
    keys: dict[str, SecretStr] = Field(default_factory=dict, references="optional")
    raw: SecretBytes | None = Field(None, references="optional")


@pytest.mark.parametrize(
    "written, path, secret",
    [
        ("token: {}", "maybe.token", lambda m: m.token),
        ("tokens: [{}]", "maybe.tokens[0]", lambda m: m.tokens[0]),
        ("user: {}", "maybe.user", lambda m: m.user),
        ("keys: {{k: {}}}", "maybe.keys.k", lambda m: m.keys["k"]),
        ("raw: {}", "maybe.raw", lambda m: m.raw),
    ],
)
def test_a_missing_optional_reference_lets_the_load_go_on(
    tmp_path, cfg, written, path, secret
):
    later = tmp_path / "later"
    config_file = cfg("maybe:\n  " + written.format(f"file://{later}") + "\n")
    loaded = load_config(sections=[Maybe], environ={"CONFIG_FILE": str(config_file)})
    held = secret(loaded.config.maybe)
    with pytest.raises(ConfigError) as caught:
        held.get_secret_value()
    assert str(caught.value) == f"{path} (file {config_file}): no file {later}"
    later.write_text("now\n")
    assert held.get_secret_value() in ("now", b"now")
    later.unlink()
    with pytest.raises(ConfigError):
        held.get_secret_value()


def test_a_blank_optional_reference_counts_as_missing(tmp_path, cfg):
    token = tmp_path / "token"
    token.write_text(" \n")
    config_file = cfg(f"maybe:\n  token: file://{token}\n")
    environ = {"CONFIG_FILE": str(config_file)}
    held = load_config(sections=[Maybe], environ=environ).config.maybe.token
    with pytest.raises(ConfigError) as caught:
        held.get_secret_value()
    assert str(caught.value) == (
        f"maybe.token (file {config_file}): blank text in file {token}"
    )
    token.write_text("now")
    assert held.get_secret_value() == "now"
    token.write_text("")  # emptied while the server runs, then the restart's load
    held = load_config(sections=[Maybe], environ=environ).config.maybe.token
    with pytest.raises(ConfigError):
        held.get_secret_value()


# -- the record and the references line (CFG-29)


def _recorded(tmp_path, cfg):
    (tmp_path / "token").write_text("t0")
    path = cfg("backends: [{url: u, password: env://BACKEND_PASSWORD}]\n")
    return load(path, GRID_TOKEN=f"file://{tmp_path}/token", BACKEND_PASSWORD="p0")


def test_the_record_lists_every_reference_in_item_order(tmp_path, cfg):
    from kubed.mcp import QuickMCP

    loaded = _recorded(tmp_path, cfg)
    assert list(loaded.references.items()) == [
        ("token", f"file://{tmp_path}/token"),
        ("backends[0].password", "env://BACKEND_PASSWORD"),
    ]
    with pytest.raises(TypeError):
        loaded.references["token"] = "x"  # type: ignore[index]
    assert QuickMCP("t", loaded=loaded).config_references == loaded.references


def _config_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "kubed.mcp.config"]


async def _serve_once(loaded) -> None:
    from fastmcp import Client

    from kubed.mcp import QuickMCP

    async with Client(QuickMCP("t", loaded=loaded).server):
        pass


async def test_the_references_line_follows_the_boot_line(tmp_path, cfg, caplog):
    caplog.set_level(logging.INFO, logger="kubed.mcp.config")
    await _serve_once(_recorded(tmp_path, cfg))
    boot, references = _config_lines(caplog)
    assert "token=*** (env GRID_TOKEN)" in boot
    assert references == (
        f"references: token=file://{tmp_path}/token, "
        "backends[0].password=env://BACKEND_PASSWORD"
    )
    assert all(r.levelno == logging.INFO for r in caplog.records)
    assert "t0" not in caplog.text and "p0" not in caplog.text


async def test_the_line_is_masked(cfg, caplog):
    caplog.set_level(logging.INFO, logger="kubed.mcp.config")
    path = cfg("maybe:\n  token: file://user:pw@host/t\n")
    loaded = load_config(sections=[Maybe], environ={"CONFIG_FILE": str(path)})
    assert loaded.references == {"maybe.token": "file://user:pw@host/t"}
    await _serve_once(loaded)
    assert _config_lines(caplog)[-1] == "references: maybe.token=file://***@host/t"
    assert "pw" not in caplog.text


async def test_no_reference_no_line(caplog):
    caplog.set_level(logging.INFO, logger="kubed.mcp.config")
    loaded = load()
    assert loaded.references == {}
    await _serve_once(loaded)
    assert len(_config_lines(caplog)) == 1


# --- The check at start (CON-6) ---------------------------------------------------


class Sees(Component):
    """Records how many reads the provider had made when it started."""

    def __init__(self) -> None:
        self.seen: list[int] = []

    async def start(self, section) -> None:
        self.seen.append(len(Vault.READS))


def _serving(path: Path, *components: Component):
    from kubed.mcp import QuickMCP

    loaded = load_config(
        sections=[Grid, Maybe],
        components=components,
        environ={"CONFIG_FILE": str(path)},
    )
    mcp = QuickMCP("t", loaded=loaded)
    mcp.add_connection("op://", settings=None, provider="vault")
    return mcp


async def _start_error(mcp) -> ConfigError:
    from fastmcp import Client

    with pytest.raises(RuntimeError) as caught:  # the client's "failed to connect"
        async with Client(mcp.server):
            pass
    assert isinstance(caught.value.__cause__, ConfigError)
    return caught.value.__cause__


async def test_the_start_reads_each_held_reference_once(cfg, vault):
    from fastmcp import Client

    vault.ANSWERS.update({"op://v/t": "t", "op://v/p": "p"})
    sees = Sees()
    path = cfg("token: op://v/t\nbackends: [{url: u, password: op://v/p}]\n")
    mcp = _serving(path, sees)
    async with Client(mcp.server):
        with pytest.raises(RuntimeError) as caught:  # CON-3
            mcp.add_connection("x://", settings=None)
    assert [url for _, url in vault.READS] == ["op://v/t", "op://v/p"]
    assert sees.seen == [2]
    assert str(caught.value) == (
        "connections are fixed once the server has started: call "
        "mcp.add_connection before run()"
    )


async def test_the_start_fails_with_every_error(cfg, vault, caplog):
    caplog.set_level(logging.INFO, logger="kubed.mcp.config")
    vault.ANSWERS["op://v/t"] = LookupError("MARK")
    sees = Sees()
    path = cfg("token: op://v/t\nbackends: [{url: u, password: abc://x}]\n")
    error = await _start_error(_serving(path, sees))
    assert str(error) == (
        "the config's references did not resolve:\n"
        f"  token (file {path}): op://v/t: nothing found\n"
        f"  backends[0].password (file {path}): no connection answers this value's "
        "prefix; the prefixes are env://, file://, op://"
    )
    assert sees.seen == []
    assert "MARK" not in str(error) and "abc" not in str(error)
    assert "abc" not in caplog.text  # no references line before the check (APP-5)


async def test_a_missing_optional_reference_doesnt_stop_the_start(cfg, vault):
    from fastmcp import Client

    mcp = _serving(cfg("maybe: {token: op://v/m}\n"))
    async with Client(mcp.server):
        pass
    assert mcp.config_references == {"maybe.token": "op://v/m"}
    vault.ANSWERS["op://v/m"] = "  "  # blank text counts as nothing found (CFG-28)
    async with Client(mcp.server):
        pass
    with pytest.raises(ConfigError):
        mcp.config.maybe.token.get_secret_value()
    vault.ANSWERS["op://v/m"] = PermissionError("MARK")
    error = await _start_error(mcp)
    assert str(error).endswith(
        ": op://v/m: the provider 'vault' raised PermissionError"
    )
