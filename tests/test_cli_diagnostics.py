"""CLI diagnostics for the stages that need no server."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from kubed.mcp import (
    Cli,
    Command,
    Config,
    ConfigError,
    Field,
    config,
    config_schema,
    load_config,
)

pytestmark = pytest.mark.unit


@config("grid")
class Grid(Config):
    url: str = Field("", arg="--grid-url")


@config("grid")
class GridSettings(BaseModel):
    url: str = ""


def _build(loaded):
    pytest.fail("the server should not be built")


@pytest.mark.parametrize("name", ["check", "inspect"])
def test_a_misplaced_command_names_the_command_but_no_values(name, capsys):
    cli = Cli(
        "grid",
        build=_build,
        sections=[Grid],
        commands={"inspect": Command(lambda inv: 0, "load", "inspect the grid")},
    )
    assert cli(["--grid-url", "private-value", name], {}) == 2
    err = capsys.readouterr().err
    assert f"{name} is a command" in err
    assert "first" in err
    assert "private-value" not in err
    assert "sys.argv" not in err


def test_a_command_word_can_still_be_a_flag_value(capsys):
    cli = Cli("grid", build=_build, sections=[Grid])
    assert cli(["check", "--grid-url", "schema"], {}) == 0
    assert 'grid.url="schema"' in capsys.readouterr().out


def test_the_library_keeps_its_argv_hint_for_a_positional():
    with pytest.raises(ConfigError) as error:
        load_config(sections=[Grid], argv=["--grid-url", "x", "check"], environ={})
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
    cli = Cli("grid", build=_build, sections=[Grid])
    assert cli(argv, {}) == 2
    err = capsys.readouterr().err
    assert "positional argument" in err
    assert "check" not in err
    assert "private-value" not in err


@pytest.mark.parametrize("word", ["--help", "schema", "check"])
def test_a_section_that_allows_unknown_keys_gets_one_line(word, capsys):
    cli = Cli("grid", build=_build, sections=[GridSettings])
    assert cli([word], {}) == 2
    assert capsys.readouterr().err == (
        "grid: GridSettings at grid allows unknown keys: "
        "give it model_config = ConfigDict(extra='forbid')\n"
    )


def test_a_loose_section_still_raises_type_error_for_library_callers():
    with pytest.raises(TypeError, match="allows unknown keys"):
        config_schema(GridSettings)


def test_a_commands_own_type_error_keeps_its_traceback(capsys):
    def broken(inv):
        raise TypeError("unexpected failure")

    cli = Cli("grid", build=_build, commands={"broken": Command(broken, "compose", "")})
    assert cli(["broken"], {}) == 1
    assert "Traceback" in capsys.readouterr().err
