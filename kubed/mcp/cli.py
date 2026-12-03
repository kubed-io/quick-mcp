"""``Cli``: the one entrypoint every server's console script points at.

``Cli(prog, build=...)`` is a callable object. Calling it reads ``sys.argv[1:]`` and
``os.environ``, runs one command at its stage (compose, load, build), and returns the
exit code. The built-in commands are ``schema``, ``check`` and ``serve``.

This module imports no FastMCP: ``schema`` and ``check`` run without it, and the server
is imported only once the build stage starts.
"""

from __future__ import annotations

import json
import os
import re
import sys
import traceback
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, cast

from pydantic import BaseModel

from ._config import (
    Config,
    ConfigError,
    LoadedConfig,
    _check_hook_mapping,
    config_schema,
    load_config,
)
from .components import Component, _components
from .logs import LOGS, LoggingSettings

if TYPE_CHECKING:
    from .app import QuickMCP

__all__ = ["Cli", "Command", "ConfigError", "Invocation", "Refused"]

Stage = Literal["compose", "load", "build"]
_STAGES: tuple[str, ...] = ("compose", "load", "build")
_NAME = re.compile(r"[a-z][a-z0-9-]*")


class Refused(Exception):
    """The server refuses to start or go on: ``Cli`` prints the message and exits.

    ``code`` is the exit code: 1, or 3 and up (2 is the config's, 0 is success).
    """

    def __init__(self, message: str, *, code: int = 1) -> None:
        if (
            isinstance(code, bool)
            or not isinstance(code, int)
            or code < 0
            or code in (0, 2)
        ):
            raise ValueError(f"code= takes 1 or 3 and up, got {code!r}")
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Invocation:
    """What a command's ``fn`` is given.

    ``argv`` is the tokens after the command word. ``loaded`` is set from the ``load``
    stage on and ``mcp`` at ``build``.
    """

    cli: Cli
    command: str
    argv: tuple[str, ...]
    environ: Mapping[str, str]
    loaded: LoadedConfig | None = None
    mcp: QuickMCP | None = None


@dataclass(frozen=True)
class Command:
    """A command: ``fn(invocation)`` runs at ``stage``, and ``help`` says what it does.

    ``fn`` returns the exit code, None meaning 0.
    """

    fn: Callable[[Invocation], int | None]
    stage: Stage
    help: str

    def __post_init__(self) -> None:
        if self.stage not in _STAGES:
            raise ValueError(
                f"stage= takes one of {', '.join(_STAGES)}, got {self.stage!r}"
            )
        if not callable(self.fn):
            raise TypeError("fn= must be callable")
        if not isinstance(self.help, str):
            raise TypeError("help= must be a str")


def _schema(inv: Invocation) -> int:
    cli = inv.cli
    schema = config_schema(*cli.sections, hooked=cli.hooked)
    print(json.dumps(schema, indent=2))
    return 0


def _check(inv: Invocation) -> int:
    assert inv.loaded is not None
    print(inv.loaded._loaded.boot_line)
    return 0


def _serve(inv: Invocation) -> int:
    assert inv.mcp is not None
    inv.mcp.run()
    return 0


BUILTIN_COMMANDS: Mapping[str, Command] = MappingProxyType(
    {
        "schema": Command(_schema, "compose", "print the config's JSON Schema"),
        "check": Command(
            _check, "load", "load the config, print its boot line and exit"
        ),
        "serve": Command(_serve, "build", "run the server (the default)"),
    }
)


def _leaves(error: BaseException) -> Iterable[BaseException]:
    """``error``, or each error in its exception groups, depth first."""
    if isinstance(error, BaseExceptionGroup):
        for each in error.exceptions:
            yield from _leaves(each)
    else:
        yield error


def _exit_for(error: BaseException) -> tuple[int, str | None]:
    """The exit code for ``error`` and the line to print, or None for its traceback.

    Exception groups are searched depth first, since a stdio lifespan failure arrives
    in one. The first error with a code of its own decides.
    """
    for each in _leaves(error):
        if isinstance(each, Refused):
            return each.code, str(each)
        if isinstance(each, ConfigError):
            return 2, str(each)
        if isinstance(each, KeyboardInterrupt):
            return 130, None
    return 1, None


def _checked(who: str, commands: object) -> Mapping[str, Command]:
    if not isinstance(commands, Mapping):
        raise TypeError(f"{who} takes a mapping of a name to a Command")
    for name, command in commands.items():
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError(
                f"{who}: command names match [a-z][a-z0-9-]*, got {name!r}"
            )
        if not isinstance(command, Command):
            raise TypeError(f"{who}[{name!r}] must be a Command")
    return commands


def _commands(
    components: Sequence[Component], commands: Mapping[str, Command] | None
) -> Mapping[str, Command]:
    """The built-ins, then each component's in order, then ``commands=``.

    Two components naming one command is a ``ValueError``.
    """
    merged = dict(BUILTIN_COMMANDS)
    given: dict[str, str] = {}
    for component in components:
        who = type(component).__name__
        for name, command in _checked(f"{who}.commands", component.commands).items():
            if name in given:
                raise ValueError(
                    f"the command {name!r} is contributed by both "
                    f"{given[name]} and {who}"
                )
            given[name] = who
            merged[name] = command
    if commands is not None:
        merged.update(_checked("commands=", commands))
    return MappingProxyType(merged)


def _names(names: Sequence[str]) -> str:
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


class Cli:
    """A server's entrypoint: ``[project.scripts] name = "pkg.main:cli"``.

    ``build(loaded)`` returns the server, built from that config. ``sections``,
    ``components`` and ``hooks`` are what ``load_config`` takes, and ``commands`` adds a
    server's own to the built-in ones, replacing a built-in of the same name.
    """

    def __init__(
        self,
        prog: str,
        *,
        build: Callable[[LoadedConfig], QuickMCP],
        sections: Iterable[type[BaseModel]] = (),
        components: Iterable[Component] = (),
        hooks: Mapping[str, Callable[[Config], BaseModel]] | None = None,
        commands: Mapping[str, Command] | None = None,
    ) -> None:
        if not isinstance(prog, str) or not prog:
            raise TypeError("prog= takes the program's name, a non-empty str")
        if not callable(build):
            raise TypeError("build= must be callable")
        checked = _components(components)
        self._prog = prog
        self._build = build
        self._components = checked
        self._extra = tuple(sections)
        self._sections = (
            *(c.section for c in checked if c.section is not None),
            *self._extra,
        )
        self._hooks = _check_hook_mapping(hooks)
        self._hooked = frozenset(self._hooks)
        self._commands = _commands(checked, commands)

    @property
    def prog(self) -> str:
        return self._prog

    @property
    def sections(self) -> tuple[type[BaseModel], ...]:
        """The components' sections, then ``sections``, as ``load_config`` composes."""
        return tuple(self._sections)

    @property
    def hooked(self) -> frozenset[str]:
        return self._hooked

    @property
    def commands(self) -> Mapping[str, Command]:
        return self._commands

    def _usage(self) -> str:
        return (
            f"usage: {self._prog} [{'|'.join(sorted(self._commands))}] [config flags]"
        )

    def _help(self) -> str:
        return self._usage()

    def _version(self) -> str:
        return "unknown"

    def _fail(self, message: str, code: int = 2) -> int:
        print(f"{self._prog}: {message}", file=sys.stderr)
        return code

    def __call__(
        self,
        argv: Sequence[str] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> int:
        tokens = list(sys.argv[1:] if argv is None else argv)
        env = os.environ if environ is None else environ
        before = tokens[: tokens.index("--")] if "--" in tokens else tokens
        if "-h" in before or "--help" in before:
            print(self._help())
            return 0
        if "--version" in before:
            print(f"{self._prog} {self._version()}")
            return 0
        if tokens and tokens[0] in self._commands:
            name, rest = tokens[0], tokens[1:]
        elif tokens and not tokens[0].startswith("-"):
            return self._fail(
                f"unknown command {tokens[0]!r}; "
                f"the commands are {_names(sorted(self._commands))}"
            )
        else:
            name, rest = "serve", tokens
        command = self._commands[name]
        if command.stage == "compose" and rest:
            return self._fail(f"{name} takes no arguments")
        try:
            return self._run(name, command, tuple(rest), env)
        except SystemExit:
            raise
        except BaseException as error:  # noqa: BLE001  # mapped to an exit code below
            code, message = _exit_for(error)
            if message is not None:
                self._fail(message, code)
            elif code == 1:
                traceback.print_exception(error, file=sys.stderr)
            return code

    def _run(
        self,
        name: str,
        command: Command,
        argv: tuple[str, ...],
        environ: Mapping[str, str],
    ) -> int:
        reach = _STAGES.index(command.stage)
        loaded: LoadedConfig | None = None
        mcp: QuickMCP | None = None
        if reach >= 1:
            loaded = load_config(
                sections=self._extra,
                components=self._components,
                argv=argv,
                environ=environ,
                hooks=self._hooks,
            )
        if reach >= 2:
            assert loaded is not None
            LOGS._setup(
                cast(LoggingSettings, loaded._loaded.provided[LoggingSettings]),
                replace_root=True,
            )
            mcp = self._build(loaded)
            from .app import QuickMCP

            if not isinstance(mcp, QuickMCP) or mcp.config is not loaded.config:
                raise TypeError(
                    "build(loaded) must return the QuickMCP built from loaded: "
                    "QuickMCP(name, loaded=loaded)"
                )
        result = command.fn(
            Invocation(
                cli=self,
                command=name,
                argv=argv,
                environ=environ,
                loaded=loaded,
                mcp=mcp,
            )
        )
        if result is None:
            return 0
        if isinstance(result, bool) or not isinstance(result, int):
            raise TypeError(
                f"the command {name!r} returned {type(result).__name__}: "
                "a command returns an int exit code or None"
            )
        return result
