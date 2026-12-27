"""``Cli``: the command word, the stages, the built-ins and the exit codes."""

from __future__ import annotations

import dataclasses
import io
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import AliasChoices, BaseModel, RootModel, SecretStr, create_model
from test_connections import Vault
from typing_extensions import TypedDict

from kubed.mcp import (
    Cli,
    Command,
    Component,
    Config,
    ConfigError,
    Field,
    LoadedConfig,
    QuickMCP,
    Refused,
    config,
    config_schema,
    load_config,
)
from kubed.mcp._connections import PROVIDERS
from kubed.mcp.cli import Invocation

pytestmark = pytest.mark.unit


@config("grid")
class Grid(Config):
    url: str | None = Field(None, doc="Where the grid is", env="GRID_URL")


class Needs(Component):
    section = Grid


def _build(loaded: LoadedConfig) -> QuickMCP:
    return QuickMCP("t", loaded=loaded)


def make(build=_build, **options) -> Cli:
    return Cli("t", build=build, components=[Needs()], **options)


def cli(argv, environ=None, **options) -> int:
    return make(**options)(argv, {} if environ is None else environ)


def test_no_command_serves_with_every_token(ran):
    assert cli(["--port", "9000"]) == 0
    assert ran == [{"transport": "stdio", "show_banner": False}]


def test_schema_prints_the_composed_schema(capsys):
    assert cli(["schema"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == config_schema(Grid)
    assert "grid" in json.loads(out)["properties"]


def test_check_prints_the_boot_line(capsys):
    assert cli(["check", "--port", "9000"]) == 0
    assert capsys.readouterr().out == "config: server.port=9000 (arg --port)\n"


def test_check_prints_the_references_line(capsys):  # CLI-4, CFG-29
    assert cli(["check"], {"REDIS_PASSWORD": "env://P", "P": "pw"}) == 0
    assert capsys.readouterr().out == (
        "config: redis.password=*** (env REDIS_PASSWORD)\n"
        "references: redis.password=env://P\n"
    )


def test_an_unknown_command_exits_2(capsys):
    assert cli(["shcema"]) == 2
    assert (
        capsys.readouterr().err
        == "t: unknown command 'shcema'; the commands are check, schema and serve\n"
    )


def test_help_wins_over_an_unknown_command(capsys):
    assert cli(["shcema", "--help"]) == 0
    assert capsys.readouterr().out.startswith("usage: t ")


def test_help_after_a_double_dash_is_not_help(capsys):
    assert cli(["--", "--help"]) == 2  # a positional, which no item takes
    assert "usage" not in capsys.readouterr().out


def test_a_compose_command_takes_no_arguments(capsys):
    assert cli(["schema", "--port", "1"]) == 2
    assert capsys.readouterr().err == "t: schema takes no arguments\n"


def test_a_load_error_prints_every_line_and_exits_2(capsys):
    code = cli([], environ={"PORT": "x", "LOG_LEVEL": "loud", "TRANSPORT": "?"})
    out, err = capsys.readouterr()
    assert code == 2 and out == "" and err.startswith("t: the config did not load:\n")
    assert "server.port (env PORT)" in err and "logging.level (env LOG_LEVEL)" in err
    assert "Traceback" not in err


def test_a_config_error_from_build_exits_2(capsys, logs_kept):
    def build(loaded):
        raise ConfigError("grid.url is required")

    assert make(build)([], {}) == 2
    assert capsys.readouterr().err == "t: grid.url is required\n"


@config("vaulted")
class Vaulted(Config):
    token: SecretStr | None = Field(None, env="VAULTED_TOKEN")


def _vaulted(loaded: LoadedConfig) -> QuickMCP:
    mcp = QuickMCP("t", loaded=loaded)
    mcp.add_connection("op://", settings=None, provider="vault")
    return mcp


@pytest.fixture
def vault():
    """test_connections' ``Vault`` as ``vault``, holding nothing."""
    for kept in (Vault.ANSWERS, Vault.BUILT, Vault.READS):
        kept.clear()
    with PROVIDERS.add("vault", Vault):
        yield Vault


def test_the_start_check_exits_2(vault, capsys, monkeypatch, root_logging, logs_kept):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO()))
    c = Cli("t", build=_vaulted, sections=[Vaulted])
    assert c(["serve"], {"VAULTED_TOKEN": "op://v/t"}) == 2  # CLI-7, CON-6
    assert capsys.readouterr().err.endswith(  # after the boot lines
        "\nt: the config's references did not resolve:\n"
        "  vaulted.token (env VAULTED_TOKEN): op://v/t: nothing found\n"
    )


def test_a_command_that_never_serves_isnt_asked(vault, capsys):
    built = Command(lambda inv: None, "build", "x")
    c = Cli("t", build=_vaulted, sections=[Vaulted], commands={"x": built})
    for command in ("check", "x"):
        assert c([command], {"VAULTED_TOKEN": "op://v/t"}) == 0
    assert vault.BUILT == [] and vault.READS == []
    assert capsys.readouterr().out.endswith("references: vaulted.token=***\n")


def test_refused_exits_with_its_code(capsys, logs_kept):
    def build(loaded):
        raise Refused("no access", code=3)

    assert make(build)([], {}) == 3
    assert capsys.readouterr().err == "t: no access\n"


@pytest.mark.parametrize("code", [0, 2, -1, 256, 1000])
def test_refused_takes_1_or_3_to_255(code):
    with pytest.raises(ValueError):
        Refused("x", code=code)


@pytest.mark.parametrize("code", [1, 3, 255])
def test_refused_keeps_a_code_in_range(code):
    assert Refused("x", code=code).code == code


@pytest.mark.parametrize("result", [256, -1])
def test_a_command_result_outside_0_to_255_is_a_value_error(result, capsys):
    command = Command(lambda inv: result, "compose", "x")
    assert cli(["x"], commands={"x": command}) == 1
    err = capsys.readouterr().err
    assert "ValueError" in err and "'x'" in err


def test_a_command_result_of_255_is_kept():
    command = Command(lambda inv: 255, "compose", "x")
    assert cli(["x"], commands={"x": command}) == 255


def test_anything_else_exits_1_with_its_traceback(capsys, logs_kept):
    def build(loaded):
        raise RuntimeError("x")

    assert make(build)([], {}) == 1
    assert "Traceback" in capsys.readouterr().err


def test_a_refused_inside_an_exception_group_keeps_its_code(logs_kept):
    def build(loaded):
        raise BaseExceptionGroup("g", [RuntimeError("a"), Refused("r", code=4)])

    assert make(build)([], {}) == 4


def test_an_interrupt_exits_130(capsys, logs_kept):
    def build(loaded):
        raise KeyboardInterrupt

    assert make(build)([], {}) == 130
    assert "Traceback" not in capsys.readouterr().err


def test_build_must_return_the_server_built_from_its_config(capsys, logs_kept):
    assert make(lambda loaded: QuickMCP("t", environ={}))([], {}) == 1
    assert "TypeError" in capsys.readouterr().err


def test_logging_is_set_up_before_the_build(capfd, ran, logs_kept):
    def build(loaded):
        logging.getLogger("kubed.build").debug("building")
        return QuickMCP("t", loaded=loaded)

    logs_kept.watch("kubed.build")
    assert make(build)([], {"LOG_LEVEL": "DEBUG"}) == 0
    err = capfd.readouterr().err
    assert re.search(r"^\S+ DEBUG kubed\.build: building$", err, re.M)


def test_a_custom_command_replaces_a_builtin_and_gets_the_invocation(capsys):
    seen: list[Invocation] = []
    command = Command(lambda inv: seen.append(inv) or 7, "load", "x")
    assert cli(["check", "--port", "9"], commands={"check": command}) == 7
    (inv,) = seen
    assert inv.command == "check" and inv.argv == ("--port", "9")
    assert inv.loaded is not None and inv.mcp is None


def test_commands_are_validated():
    with pytest.raises(ValueError):
        Command(lambda inv: 0, "later", "x")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Command(1, "load", "x")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Command(lambda inv: 0, "load", 1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        make(commands={"Bad_Name": Command(lambda inv: 0, "load", "x")})


def test_the_cli_reports_what_it_was_given():
    c = make()
    assert c.prog == "t" and c.sections == (Grid,) and c.hooked == frozenset()
    assert set(c.commands) == {"check", "schema", "serve"}


def test_schema_and_check_import_no_fastmcp():
    out = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
import json, sys
from kubed.mcp import Cli
c = Cli("t", build=lambda loaded: None)
a = c(["schema"], {})
b = c(["check"], {})
print(json.dumps({"codes": [a, b], "fastmcp": "fastmcp" in sys.modules}))
""",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.splitlines()[-1]) == {
        "codes": [0, 0],
        "fastmcp": False,
    }


def test_a_cli_reads_sys_argv_and_os_environ_when_called_bare(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["t", "check"])
    monkeypatch.setenv("PORT", "9001")
    assert Cli("t", build=_build)() == 0
    assert capsys.readouterr().out == "config: server.port=9001 (env PORT)\n"


def _noop(inv):
    return 0


def test_a_component_adds_a_command(capsys):
    class Dump(Component):
        commands = {  # noqa: RUF012
            "dump": Command(
                lambda inv: print(inv.loaded.config.server.port), "load", "the port"
            )
        }

    c = Cli("t", build=_build, components=[Dump()])
    assert c(["dump", "--port", "7"], {}) == 0
    assert capsys.readouterr().out == "7\n"
    assert "dump" in c.commands


def test_a_commands_return_is_its_exit_code():
    assert cli(["x"], commands={"x": Command(lambda inv: 5, "compose", "x")}) == 5
    assert cli(["x"], commands={"x": Command(lambda inv: None, "compose", "x")}) == 0


@pytest.mark.parametrize("value", [True, "3", 2.0])
def test_a_commands_non_int_return_is_a_type_error(value, capsys):
    command = Command(lambda inv: value, "compose", "x")
    assert cli(["x"], commands={"x": command}) == 1
    err = capsys.readouterr().err
    assert "TypeError" in err and "'x'" in err


def test_a_component_replaces_a_built_in(capsys):
    class Own(Component):
        commands = {"check": Command(lambda inv: 9, "load", "own")}  # noqa: RUF012

    assert Cli("t", build=_build, components=[Own()])(["check"], {}) == 9


def test_commands_replace_a_components_and_a_built_in(ran):
    seen = []

    class Own(Component):
        commands = {"serve": Command(lambda inv: 8, "build", "component's")}  # noqa: RUF012

    def mine(inv):
        seen.append(inv.mcp)
        return 4

    c = Cli(
        "t",
        build=_build,
        components=[Own()],
        commands={"serve": Command(mine, "build", "mine")},
    )
    assert c([], {}) == 4
    assert isinstance(seen[0], QuickMCP) and ran == []


def test_two_components_naming_one_command_is_a_value_error():
    class A(Component):
        commands = {"dump": Command(_noop, "load", "a")}  # noqa: RUF012

    class B(Component):
        commands = {"dump": Command(_noop, "load", "b")}  # noqa: RUF012

    with pytest.raises(
        ValueError, match="the command 'dump' is contributed by both A and B"
    ):
        Cli("t", build=_build, components=[A(), B()])


@pytest.mark.parametrize("name", ["", "Dump", "-x", "a b", "1x"])
def test_a_command_name_is_a_word(name):
    class Bad(Component):
        commands = {name: Command(_noop, "load", "x")}  # noqa: RUF012

    with pytest.raises(ValueError):
        Cli("t", build=_build, components=[Bad()])


def test_a_command_at_compose_gets_no_config():
    seen = []
    command = Command(lambda inv: seen.append(inv), "compose", "x")
    assert cli(["x"], commands={"x": command}) == 0
    assert seen[0].loaded is None and seen[0].mcp is None


def test_commands_and_its_values_are_checked():
    class Bad(Component):
        commands = ["dump"]  # noqa: RUF012

    class Worse(Component):
        commands = {"dump": print}  # noqa: RUF012

    with pytest.raises(TypeError, match="Bad"):
        Cli("t", build=_build, components=[Bad()])
    with pytest.raises(TypeError, match="Worse"):
        Cli("t", build=_build, components=[Worse()])
    with pytest.raises(TypeError):
        make(commands=["x"])
    with pytest.raises(TypeError):
        make(commands={"x": print})


def test_a_component_has_no_commands_by_default():
    assert dict(Component().commands) == {}


def test_check_with_a_real_build_never_runs_the_server(ran, capsys, logs_kept):
    # check stops at load, so build and the server's run() are never reached
    built = []
    c = make(lambda loaded: built.append(1) or _build(loaded))
    assert c(["check"], {}) == 0 and built == [] and ran == []


def test_two_runs_in_one_process_leave_one_root_handler(logs_kept, ran):
    c = make()
    assert c([], {}) == 0 and c([], {}) == 0
    handlers = [
        h for h in logging.getLogger().handlers if isinstance(h, logging.StreamHandler)
    ]
    assert len(logging.getLogger().handlers) == 1 and len(handlers) == 1


def test_run_does_not_set_logging_up_again_after_the_cli_did(
    logs_kept, ran, monkeypatch
):
    from kubed.mcp.logs import LOGS

    setups = []
    real = LOGS._setup
    monkeypatch.setattr(
        LOGS, "_setup", lambda *a, **k: setups.append(k) or real(*a, **k)
    )
    assert make()([], {}) == 0
    assert setups == [{"replace_root": True}]


def test_a_default_factory_shows_its_value_in_help(capsys):
    assert cli(["--help"]) == 0
    out = capsys.readouterr().out
    assert "a factory" not in out
    assert re.search(r"telemetry\.tags.*default \{\}", out), out


@config("outer")
class Outer(Config):
    class Inner(Config):
        deep: int = Field(3, doc="How deep.", env="DEEP", arg="--deep")

    inner: Inner = Field(default_factory=Inner)


@config("keyed")
class Keyed(Config):
    token: SecretStr = Field(SecretStr("hunter2"), doc="The token.", env="TOKEN")
    need: str = Field(env="NEED", arg="--need")


@pytest.mark.parametrize(
    "argv", [["-h"], ["--help"], ["check", "--port", "1", "-h"], ["bogus", "--help"]]
)
def test_help_anywhere_before_a_double_dash_prints_and_exits_0(argv, capsys):
    assert cli(argv) == 0
    assert capsys.readouterr().out.startswith("usage: t [<command>]")


def test_a_help_after_a_double_dash_is_not_help(capsys):
    assert cli(["--", "-h"]) == 2
    assert capsys.readouterr().out == ""


def test_help_is_exactly_this_for_one_small_server(capsys):
    c = Cli("t", build=_build, sections=[Needs.section])
    assert c(["--help"], {}) == 0
    out = capsys.readouterr().out
    assert "  grid.url  GRID_URL  default null\n      Where the grid is\n" in out
    assert out.startswith(
        "usage: t [<command>] [--<flag> <value> ...]\n\ncommands:\n"
        "  check   load the config, print its boot line and exit\n"
        "  schema  print the config's JSON Schema\n"
        "  serve   run the server (the default)\n\n"
        "config, from a YAML file, then env vars, then flags:\n"
        "  --config-file  CONFIG_FILE\n"
        "      The YAML file the config is read from; none is read unless named.\n"
    )
    assert out.endswith("\n") and not out.endswith("\n\n")


def test_help_names_every_item_at_any_depth(capsys):
    assert Cli("t", build=_build, sections=[Outer])(["-h"], {}) == 0
    out = capsys.readouterr().out
    assert "  outer.inner.deep  --deep  DEEP  default 3\n      How deep.\n" in out


def test_help_never_shows_a_sensitive_default(capsys):
    assert Cli("t", build=_build, sections=[Keyed])(["-h"], {}) == 0
    out = capsys.readouterr().out
    assert "  keyed.token  TOKEN  sensitive\n      The token.\n" in out
    assert "hunter2" not in out
    assert "  keyed.need  --need  NEED  required\n" in out


def test_help_shows_no_names_for_a_hooked_section(capsys):
    c = Cli("t", build=_build, hooks={"server": lambda config: config.server})
    assert c(["-h"], {}) == 0
    out = capsys.readouterr().out
    assert "  server.port  default 8000\n" in out
    assert "--port" not in out


def test_help_lists_a_components_command(capsys):
    class Dump(Component):
        commands = {"dump": Command(_noop, "load", "dump it")}  # noqa: RUF012

    Cli("t", build=_build, components=[Dump()])(["-h"], {})
    assert "  dump    dump it\n" in capsys.readouterr().out


def test_version_prints_the_distribution(capsys):
    import kubed.mcp

    assert Cli("kubed-mcp", build=_build)(["--version"]) == 0
    assert capsys.readouterr().out == f"kubed-mcp {kubed.mcp.__version__}\n"


def test_version_reads_the_console_scripts_distribution(monkeypatch, capsys):
    from importlib import metadata

    class Dist:
        version = "1.2.3"

    class Point:
        dist = Dist()

    def fake(**selection):
        assert selection == {"group": "console_scripts", "name": "mcp-kb"}
        return [Point()]

    monkeypatch.setattr(metadata, "entry_points", fake)
    assert Cli("mcp-kb", build=_build)(["--version"]) == 0
    assert capsys.readouterr().out == "mcp-kb 1.2.3\n"


def test_an_unknown_distribution_is_unknown(capsys):
    assert Cli("nope", build=_build)(["--version"]) == 0
    assert capsys.readouterr().out == "nope unknown\n"


def test_distribution_names_the_version_source(capsys):
    import kubed.mcp

    assert Cli("nope", build=_build, distribution="kubed-mcp")(["--version"]) == 0
    assert capsys.readouterr().out == f"nope {kubed.mcp.__version__}\n"


def test_a_clash_between_same_named_classes_names_their_modules():
    def one():
        class Dump(Component):
            commands = {"dump": Command(_noop, "load", "x")}  # noqa: RUF012

        return Dump()

    with pytest.raises(ValueError, match=r"both .*one\.<locals>\.Dump and .*Dump"):
        Cli("t", build=_build, components=[one(), one()])


def test_an_entry_point_without_a_version_falls_back(monkeypatch, capsys):
    from importlib import metadata

    class Dist:
        version = None

    class Point:
        dist = Dist()

    monkeypatch.setattr(metadata, "entry_points", lambda **selection: [Point()])
    assert Cli("nope", build=_build)(["--version"]) == 0
    assert capsys.readouterr().out == "nope unknown\n"


# -- a command's own arguments (CLI-10 to CLI-12) ------------------------------


def _job_arguments(parser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start", help="start a job")
    start.add_argument("--name", required=True)
    start.add_argument("--label", action="append", default=[])
    actions.add_parser("stop", help="stop the job")


def _job(stage, seen: list[Invocation] | None = None) -> Command:
    def fn(inv: Invocation) -> None:
        if seen is not None:
            seen.append(inv)

    return Command(fn, stage, "start and stop a job", arguments=_job_arguments)


def test_a_command_parses_its_own_arguments_and_subcommands():
    seen: list[Invocation] = []
    argv = ["job", "start", "--name", "a", "--label", "k=v", "--label", "x=y"]
    assert cli(argv, commands={"job": _job("load", seen)}) == 0
    (inv,) = seen
    assert inv.command == "job"
    assert inv.argv == ("start", "--name", "a", "--label", "k=v", "--label", "x=y")
    assert vars(inv.args) == {"action": "start", "name": "a", "label": ["k=v", "x=y"]}


def test_a_command_with_arguments_loads_the_config_from_the_environment_alone():
    seen: list[Invocation] = []
    environ = {"PORT": "9001", "GRID_URL": "http://grid"}
    assert cli(["job", "stop"], environ, commands={"job": _job("load", seen)}) == 0
    (inv,) = seen
    assert inv.args.action == "stop"
    assert inv.loaded is not None and inv.mcp is None
    assert inv.loaded.config.server.port == 9001
    assert inv.loaded.config.grid.url == "http://grid"


def test_a_command_with_arguments_reads_the_config_file_its_env_var_names(tmp_path):
    file = tmp_path / "config.yaml"
    file.write_text("server:\n  port: 9002\n")
    seen: list[Invocation] = []
    environ = {"CONFIG_FILE": str(file)}
    assert cli(["job", "stop"], environ, commands={"job": _job("load", seen)}) == 0
    assert seen[0].loaded.config.server.port == 9002


def test_a_commands_own_flag_never_reaches_the_config(capsys):
    seen: list[Invocation] = []
    argv = ["job", "start", "--name", "a", "--port", "1"]
    assert cli(argv, commands={"job": _job("load", seen)}) == 2
    assert seen == []
    err = capsys.readouterr().err
    assert err.startswith("usage: t job ")
    assert "t job: error: unrecognized arguments: --port 1\n" in err


def test_a_usage_error_loads_no_config_and_exits_2(capsys):
    environ = {"PORT": "x"}  # a config that does not load
    assert cli(["job", "start"], environ, commands={"job": _job("load")}) == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("usage: t job start ")
    assert err.endswith(
        "t job start: error: the following arguments are required: --name\n"
    )
    assert "config" not in err


def test_a_config_that_does_not_load_still_fails_a_command_with_arguments(capsys):
    assert cli(["job", "stop"], {"PORT": "x"}, commands={"job": _job("load")}) == 2
    err = capsys.readouterr().err
    assert err.startswith("t: the config did not load:\n")
    assert "server.port (env PORT)" in err


def test_a_compose_command_with_arguments_takes_them_and_loads_nothing():
    seen: list[Invocation] = []
    argv = ["job", "start", "--name", "a"]
    assert cli(argv, {"PORT": "x"}, commands={"job": _job("compose", seen)}) == 0
    (inv,) = seen
    assert inv.args.name == "a" and inv.loaded is None and inv.mcp is None


def test_a_build_command_with_arguments_gets_the_server_built_from_the_environment(
    logs_kept,
):
    seen: list[Invocation] = []
    environ = {"PORT": "9003"}
    assert cli(["job", "stop"], environ, commands={"job": _job("build", seen)}) == 0
    (inv,) = seen
    assert isinstance(inv.mcp, QuickMCP) and inv.mcp.config is inv.loaded.config
    assert inv.mcp.config.server.port == 9003


def test_a_command_without_arguments_has_no_args():
    seen: list[Invocation] = []
    command = Command(seen.append, "load", "x")
    assert command.arguments is None
    assert cli(["x", "--port", "9"], commands={"x": command}) == 0
    assert seen[0].args is None and seen[0].loaded.config.server.port == 9


def test_arguments_must_be_callable():
    with pytest.raises(TypeError):
        Command(_noop, "load", "x", arguments=1)  # type: ignore[arg-type]


def test_an_arguments_hook_that_fails_exits_1_with_its_traceback(capsys):
    def broken(parser):
        raise RuntimeError("no parser")

    command = Command(_noop, "compose", "x", arguments=broken)
    assert cli(["x"], commands={"x": command}) == 1
    err = capsys.readouterr().err
    assert "Traceback" in err and "RuntimeError: no parser" in err


@pytest.mark.parametrize("word", ["-h", "--help"])
def test_help_after_the_command_word_is_the_commands_own(word, capsys):
    assert cli(["job", word], commands={"job": _job("load")}) == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: t job [-h] {start,stop} ...\n")
    assert "start and stop a job" in out and "start a job" in out
    assert "--config-file" not in out


def test_help_after_a_subcommand_is_the_subcommands_own(capsys):
    assert cli(["job", "start", "--help"], commands={"job": _job("load")}) == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: t job start [-h] --name NAME [--label LABEL]\n")


def test_the_clis_help_prints_a_commands_usage_under_it(capsys):
    assert cli(["--help", "job"], commands={"job": _job("load")}) == 0
    out = capsys.readouterr().out
    assert (
        "  job     start and stop a job\n"
        "          usage: t job [-h] {start,stop} ...\n"
        "  schema  " in out
    )
    assert "config, from a YAML file, then env vars, then flags:\n" in out


def test_version_after_the_command_word_is_the_commands(capsys):
    assert cli(["job", "stop", "--version"], commands={"job": _job("load")}) == 2
    assert "unrecognized arguments: --version" in capsys.readouterr().err


# -- the real entrypoint, in a process of its own -----------------------------

# -- diagnostics: a misplaced command word, and a section the config refuses


@config("grid")
class Flagged(Config):
    url: str = Field("", arg="--grid-url")


def _unbuilt(loaded: LoadedConfig) -> QuickMCP:
    pytest.fail("the server should not be built")


def _diagnosing(**options) -> Cli:
    return Cli("grid", build=_unbuilt, **options)


@pytest.mark.parametrize("name", ["check", "inspect"])
def test_a_misplaced_command_names_the_command_but_no_values(name, capsys):
    run = _diagnosing(
        sections=[Flagged],
        commands={"inspect": Command(lambda inv: 0, "load", "inspect the grid")},
    )
    assert run(["--grid-url", "private-value", name], {}) == 2
    assert capsys.readouterr().err == (
        "grid: the config did not load:\n"
        "  the arguments (arg): no item takes a positional argument, got 1; "
        f"{name} is a command: put it first\n"
    )


def test_a_command_word_can_still_be_a_flag_value(capsys):
    assert _diagnosing(sections=[Flagged])(["check", "--grid-url", "schema"], {}) == 0
    assert 'grid.url="schema"' in capsys.readouterr().out


def test_the_library_keeps_its_argv_hint_for_a_positional():
    with pytest.raises(ConfigError) as error:
        load_config(sections=[Flagged], argv=["--grid-url", "x", "check"], environ={})
    assert "argv=sys.argv[1:]" in str(error.value)
    assert "check" not in str(error.value)


@pytest.mark.parametrize(
    "argv",
    [
        ["--grid-url", "check", "private-value"],
        ["--unknown", "check", "private-value"],
        ["--", "check", "private-value"],
    ],
)
def test_values_and_tokens_after_double_dash_are_never_commands(argv, capsys):
    assert _diagnosing(sections=[Flagged])(argv, {}) == 2
    err = capsys.readouterr().err
    assert "positional argument" in err
    assert "check" not in err
    assert "private-value" not in err


@dataclasses.dataclass
class Point:
    x: int = 0


class Typed(TypedDict):
    x: int


class Pod(Config):
    host: str = Field("", env="POD_HOST")


class Named(Config):
    url: str = Field("", env="GRID_URL")


@config("grid")
class Hosts(RootModel[list[str]]):
    pass


@config("grid")
class Unresolved(Config):
    later: NeverDefined | None = None  # noqa: F821


class Unstamped(Config):
    url: str = ""


def _section(base: type[BaseModel] = Config, **fields: Any) -> type[BaseModel]:
    return config("grid")(create_model("GridSection", __base__=base, **fields))


# Every refusal the config makes while it composes the sections, one of each kind.
REFUSED = {
    "loose": lambda: _section(BaseModel, url=(str, "")),
    "root model": lambda: Hosts,
    "dataclass": lambda: _section(point=(Point | None, None)),
    "typed dict": lambda: _section(value=(Typed | None, None)),
    "unresolved": lambda: Unresolved,
    "not secret": lambda: _section(token=(str, Field("", sensitive=True))),
    "drops a name": lambda: _section(Named, url=(str, "")),
    "alias": lambda: _section(
        url=(str, Field("", env="GRID_URL", validation_alias=AliasChoices("a", "b")))
    ),
    "inside": lambda: _section(urls=(list[Annotated[str, Field(env="GRID_URL")]], [])),
    "not a flag": lambda: _section(url=(str, Field("", arg="grid-url"))),
    "not an env": lambda: _section(url=(str, Field("", env="A=B"))),
    "held": lambda: _section(pods=(list[Pod], [])),
    "unstamped": lambda: Unstamped,
    "instance": lambda: Flagged(),
}


@pytest.mark.parametrize("kind", REFUSED)
def test_every_refused_section_is_a_type_error_for_the_library(kind):
    sections = [REFUSED[kind]()]
    with pytest.raises(TypeError) as schema:
        config_schema(*sections)
    with pytest.raises(TypeError) as loaded:
        load_config(sections=sections, environ={})
    assert str(schema.value) == str(loaded.value)
    assert "\n" not in str(loaded.value)


@pytest.mark.parametrize("words", [["--help"], ["schema"], ["check"], []])
@pytest.mark.parametrize("kind", REFUSED)
def test_every_refused_section_is_one_line_and_exit_2(kind, words, capsys):
    sections = [REFUSED[kind]()]
    with pytest.raises(TypeError) as refused:
        load_config(sections=sections, environ={})
    assert _diagnosing(sections=sections)(words, {}) == 2
    out, err = capsys.readouterr()
    assert (out, err) == ("", f"grid: {refused.value}\n")


def test_a_commands_own_type_error_keeps_its_traceback(capsys):
    def broken(inv):
        raise TypeError("unexpected failure")

    run = _diagnosing(commands={"broken": Command(broken, "compose", "")})
    assert run(["broken"], {}) == 1
    assert "Traceback" in capsys.readouterr().err


CLI_SERVER = Path(__file__).with_name("cli_server.py")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _run(*args: str, stdin=subprocess.DEVNULL, **env: str):
    return subprocess.run(
        [sys.executable, str(CLI_SERVER), *args],
        env={**os.environ, **env},
        stdin=stdin,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_a_refused_start_on_http_exits_with_its_code():  # Review Focus 5
    process = _run("--transport", "http", "--port", str(_free_port()), GATE="closed")
    assert process.returncode == 3, process.stderr
    assert "cli-server: gate closed" in process.stderr
    assert "Traceback" not in process.stderr


def test_a_refused_start_on_http_keeps_a_code_uvicorn_does_not_own():
    # uvicorn's own failed-startup code is 3, so 4 shows the Refused code is the one kept
    process = _run(
        "--transport", "http", "--port", str(_free_port()), GATE="closed", GATE_CODE="4"
    )
    assert process.returncode == 4, process.stderr
    assert "cli-server: gate closed" in process.stderr


def test_a_refused_start_on_stdio_exits_with_its_code():
    process = _run(GATE="closed")
    assert process.returncode == 3, process.stderr
    assert "cli-server: gate closed" in process.stderr


def test_the_entrypoint_serves_and_stops_cleanly():
    from test_shutdown import served

    with served(script=CLI_SERVER) as server:
        seconds, err = server.stop()
    # SIGTERM is Kubernetes' stop: every component stops first, and the exit is 0 (CLI-7)
    assert server.process.returncode == 0, err
    assert "gate: stopped" in err
    assert "Traceback" not in err
    assert seconds < 15


def _stdio_signalled(sig: int):
    """The stdio entrypoint, once it has started, sent ``sig``: (returncode, stderr)."""
    process = subprocess.Popen(
        [sys.executable, str(CLI_SERVER)],
        env={**os.environ},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        time.sleep(3)  # imports and start; there is no port to wait on
        assert process.poll() is None, process.stderr.read()
        process.send_signal(sig)
        _, err = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
    return process.returncode, err


def test_sigterm_on_stdio_is_a_clean_stop():
    code, err = _stdio_signalled(signal.SIGTERM)
    assert code == 0, err
    assert "gate: stopped" in err
    assert "Traceback" not in err


def test_a_second_sigterm_during_a_slow_stop_kills_at_once():
    import queue
    import threading

    process = subprocess.Popen(
        [sys.executable, str(CLI_SERVER)],
        env={**os.environ, "SLOW_STOP": "1"},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    lines: queue.Queue[str] = queue.Queue()
    threading.Thread(
        target=lambda: [lines.put(line.strip()) for line in process.stdout],
        daemon=True,
    ).start()
    try:
        time.sleep(3)  # imports and start; there is no port to wait on
        assert process.poll() is None, process.stderr.read()
        process.send_signal(signal.SIGTERM)
        while lines.get(timeout=15) != "stop-begin":
            pass
        process.send_signal(signal.SIGTERM)
        start = time.monotonic()
        process.wait(timeout=5)
        assert time.monotonic() - start < 5
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
    assert process.returncode == -signal.SIGTERM, process.stderr.read()


def test_sigint_on_stdio_exits_130_and_stops_the_components():
    code, err = _stdio_signalled(signal.SIGINT)
    assert code == 130, err
    assert "gate: stopped" in err
    assert "Traceback" not in err


def test_the_entrypoint_exits_2_on_a_config_error():
    process = _run(PORT="x")
    assert process.returncode == 2, process.stderr
    assert process.stderr.count("cli-server: ") == 1
    assert process.stdout == ""


def test_the_entrypoint_runs_a_command_with_its_own_arguments():
    process = _run("job", "start", "--name", "a", "--label", "k=v", PORT="9004")
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout) == {
        "action": "start",
        "name": "a",
        "label": ["k=v"],
        "port": 9004,
    }


def test_the_entrypoint_exits_2_on_a_commands_usage_error():
    process = _run("job")
    assert process.returncode == 2, process.stderr
    assert process.stderr.startswith("usage: cli-server job ")
    assert "cli-server job: error: the following arguments are required" in (
        process.stderr
    )
    assert process.stdout == ""


def test_kubed_mcp_exports_the_cli_names():
    import kubed.mcp
    from kubed.mcp import LoggingSettings, Logs

    assert kubed.mcp.Cli is kubed.mcp.cli.Cli
    assert kubed.mcp.Command is kubed.mcp.cli.Command
    assert kubed.mcp.Refused is kubed.mcp.cli.Refused
    assert kubed.mcp.ConfigError is kubed.mcp._config.ConfigError
    assert (Logs, LoggingSettings) == (kubed.mcp.Logs, kubed.mcp.LoggingSettings)
