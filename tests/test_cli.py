"""``Cli``: the command word, the stages, the built-ins and the exit codes."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys

import pytest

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
)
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
    assert capsys.readouterr().out == "config: serving.port=9000 (arg --port)\n"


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
    assert "serving.port (env PORT)" in err and "logging.level (env LOG_LEVEL)" in err
    assert "Traceback" not in err


def test_a_config_error_from_build_exits_2(capsys, logs_kept):
    def build(loaded):
        raise ConfigError("grid.url is required")

    assert make(build)([], {}) == 2
    assert capsys.readouterr().err == "t: grid.url is required\n"


def test_refused_exits_with_its_code(capsys, logs_kept):
    def build(loaded):
        raise Refused("no access", code=3)

    assert make(build)([], {}) == 3
    assert capsys.readouterr().err == "t: no access\n"


@pytest.mark.parametrize("code", [0, 2, -1])
def test_refused_takes_1_or_3_and_up(code):
    with pytest.raises(ValueError):
        Refused("x", code=code)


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
    assert capsys.readouterr().out == "config: serving.port=9001 (env PORT)\n"
