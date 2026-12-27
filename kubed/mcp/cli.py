"""``Cli``: the one entrypoint every server's console script points at.

``Cli(prog, build=...)`` is a callable object. Calling it reads ``sys.argv[1:]`` and
``os.environ``, runs one command at its stage (compose, load, build), and returns the
exit code. The built-in commands are ``schema``, ``check`` and ``serve``. A command may
take arguments and subcommands of its own through an ``argparse`` parser it fills; its
tokens then never reach the config, which loads from its file and env vars alone.

This module imports no FastMCP: ``schema`` and ``check`` run without it, and the server
is imported only once the build stage starts.
"""

from __future__ import annotations

import argparse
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
from pydantic.fields import FieldInfo

from ._config import (
    _RESERVED,
    Config,
    ConfigError,
    LoadedConfig,
    _check_hook_mapping,
    _checked_components,
    _compose,
    _is_hooked,
    _json,
    _load,
    _masked,
    _SectionError,
    config_schema,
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

    ``code`` is the exit code: 1, or 3 to 255 (2 is the config's, 0 is success, and a
    process exit status is a byte).
    """

    def __init__(self, message: str, *, code: int = 1) -> None:
        if (
            isinstance(code, bool)
            or not isinstance(code, int)
            or code > 255
            or code in (0, 2)
            or code < 0
        ):
            raise ValueError(f"code= takes 1 or 3 to 255, got {code!r}")
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Invocation:
    """What a command's ``fn`` is given.

    ``argv`` is the tokens after the command word. ``loaded`` is set from the ``load``
    stage on and ``mcp`` at ``build``. ``args`` is what the command's own parser made of
    ``argv``, for a command with ``arguments``; None for any other.
    """

    cli: Cli
    command: str
    argv: tuple[str, ...]
    environ: Mapping[str, str]
    loaded: LoadedConfig | None = None
    mcp: QuickMCP | None = None
    args: argparse.Namespace | None = None


@dataclass(frozen=True)
class Command:
    """A command: ``fn(invocation)`` runs at ``stage``, and ``help`` says what it does.

    ``fn`` returns the exit code, None meaning 0. ``arguments(parser)``, when given,
    adds the command's own options, positionals and subparsers to an ``argparse``
    parser: the tokens after the command word are parsed by it, never read as config
    flags, and the config loads from its file and env vars alone.
    """

    fn: Callable[[Invocation], int | None]
    stage: Stage
    help: str
    arguments: Callable[[argparse.ArgumentParser], object] | None = None

    def __post_init__(self) -> None:
        if self.stage not in _STAGES:
            raise ValueError(
                f"stage= takes one of {', '.join(_STAGES)}, got {self.stage!r}"
            )
        if not callable(self.fn):
            raise TypeError("fn= must be callable")
        if not isinstance(self.help, str):
            raise TypeError("help= must be a str")
        if self.arguments is not None and not callable(self.arguments):
            raise TypeError("arguments= must be callable or None")


def _schema(inv: Invocation) -> int:
    cli = inv.cli
    schema = config_schema(*cli.sections, hooked=cli.hooked)
    print(json.dumps(schema, indent=2))
    return 0


def _check(inv: Invocation) -> int:
    assert inv.loaded is not None
    print(inv.loaded._loaded.boot_line)
    line = inv.loaded._loaded.references.unchecked_line
    if line is not None:
        print(line)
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
        if isinstance(each, (ConfigError, _SectionError)):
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
    given: dict[str, type] = {}
    for component in components:
        cls = type(component)
        for name, command in _checked(
            f"{cls.__name__}.commands", component.commands
        ).items():
            if name in given:
                first = given[name]
                a, b = first.__name__, cls.__name__
                if a == b:  # one name, two modules: say where each is from
                    a = f"{first.__module__}.{first.__qualname__}"
                    b = f"{cls.__module__}.{cls.__qualname__}"
                raise ValueError(
                    f"the command {name!r} is contributed by both {a} and {b}"
                )
            given[name] = cls
            merged[name] = command
    if commands is not None:
        merged.update(_checked("commands=", commands))
    return MappingProxyType(merged)


def _default(info: FieldInfo) -> str:
    if info.is_required():
        return "required"
    return f"default {_json(_masked(info.get_default(call_default_factory=True)))}"


def _parser(prog: str, name: str, command: Command) -> argparse.ArgumentParser:
    """The command's own parser, filled by its ``arguments``."""
    assert command.arguments is not None
    # Plain text, as the rest of the CLI's: 3.14's argparse colours by default, and
    # its subparsers inherit the choice.
    plain = {"color": False} if sys.version_info >= (3, 14) else {}
    parser = argparse.ArgumentParser(
        prog=f"{prog} {name}",
        description=command.help or None,
        allow_abbrev=False,
        **plain,
    )
    command.arguments(parser)
    return parser


def _help(cli: Cli) -> str:
    """The help text, generated from the config's items and the commands."""
    lines = [f"usage: {cli.prog} [<command>] [--<flag> <value> ...]", ""]
    commands = cli.commands
    width = max(map(len, commands))
    lines.append("commands:")
    for name in sorted(commands):
        command = commands[name]
        lines.append(f"  {name.ljust(width)}  {command.help}".rstrip())
        if command.arguments is not None:
            usage = _parser(cli.prog, name, command).format_usage().strip()
            lines += [f"  {' ' * width}  {line}" for line in usage.splitlines()]
    lines += [
        "",
        "config, from a YAML file, then env vars, then flags:",
        f"  {_RESERVED['arg']}  {_RESERVED['env']}",
        "      The YAML file the config is read from; none is read unless named.",
    ]
    for item in _compose([cli.sections], hooked=cli.hooked).items:
        hooked = _is_hooked(item, cli.hooked)
        env, arg = (None, None) if hooked else (item.env, item.arg)
        if not item.leaf and env is None and arg is None:
            continue
        status = "sensitive" if item.sensitive else _default(item.info)
        if item.sensitive and item.info.is_required():
            status = "required, sensitive"
        words = [item.path, arg, env, status]
        lines.append("  " + "  ".join(w for w in words if w))
        for line in (item.info.description or "").splitlines():
            lines.append(f"      {line}".rstrip())
    return "\n".join(lines)


def _version(prog: str, distribution: str | None = None) -> str:
    """The version of the ``console_scripts`` entry point named ``prog``'s distribution.

    ``distribution`` names one outright. Failing both, the distribution named ``prog``,
    else ``unknown``.
    """
    from importlib import metadata

    if distribution is None:
        for point in metadata.entry_points(group="console_scripts", name=prog):
            if point.dist is not None and point.dist.version:
                return point.dist.version
    try:
        return metadata.version(prog if distribution is None else distribution)
    except metadata.PackageNotFoundError:
        return "unknown"


def _names(names: Sequence[str]) -> str:
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


class Cli:
    """A server's entrypoint: ``[project.scripts] name = "pkg.main:cli"``.

    ``build(loaded)`` returns the server, built from that config. ``sections``,
    ``components`` and ``hooks`` are what ``load_config`` takes, and ``commands`` adds a
    server's own to the built-in ones, replacing a built-in of the same name.
    ``distribution`` names the distribution ``--version`` reads, in place of the one
    that ``prog`` names.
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
        distribution: str | None = None,
    ) -> None:
        if not isinstance(prog, str) or not prog:
            raise TypeError("prog= takes the program's name, a non-empty str")
        if not callable(build):
            raise TypeError("build= must be callable")
        checked = _components(components)
        self._prog = prog
        self._build = build
        self._components = checked
        self._sections = (
            *(c.section for c in checked if c.section is not None),
            *sections,
        )
        self._hooks = _check_hook_mapping(hooks)
        self._hooked = frozenset(self._hooks)
        self._commands = _commands(checked, commands)
        self._distribution = distribution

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
        if tokens and tokens[0] in self._commands:
            command = self._commands[tokens[0]]
            if command.arguments is not None:
                return self._own(tokens[0], command, tokens[1:], env)
        before = tokens[: tokens.index("--")] if "--" in tokens else tokens
        if "-h" in before or "--help" in before:
            try:
                print(_help(self))
            except _SectionError as error:
                return self._failed(error)
            return 0
        if "--version" in before:
            print(f"{self._prog} {_version(self._prog, self._distribution)}")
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
        return self._guarded(name, command, tuple(rest), env)

    def _own(
        self,
        name: str,
        command: Command,
        rest: Sequence[str],
        environ: Mapping[str, str],
    ) -> int:
        """A command with arguments: its parser reads every token, before any stage."""
        try:
            parser = _parser(self._prog, name, command)
            args = parser.parse_args(list(rest))
        except SystemExit as stop:  # argparse's help (0) or usage error (2)
            code = stop.code
            return code if isinstance(code, int) else (0 if code is None else 2)
        except BaseException as error:  # noqa: BLE001  # mapped to an exit code below
            return self._failed(error)
        return self._guarded(name, command, tuple(rest), environ, args)

    def _guarded(
        self,
        name: str,
        command: Command,
        argv: tuple[str, ...],
        environ: Mapping[str, str],
        args: argparse.Namespace | None = None,
    ) -> int:
        try:
            return self._run(name, command, argv, environ, args)
        except SystemExit:
            raise
        except BaseException as error:  # noqa: BLE001  # mapped to an exit code below
            return self._failed(error)

    def _failed(self, error: BaseException) -> int:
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
        args: argparse.Namespace | None = None,
    ) -> int:
        reach = _STAGES.index(command.stage)
        loaded: LoadedConfig | None = None
        mcp: QuickMCP | None = None
        if reach >= 1:
            # As load_config() loads, but only the CLI knows the command names that
            # explain a stray positional.
            checked = _checked_components(self._components)
            loaded = LoadedConfig(
                _load(
                    [self._sections],
                    None,
                    # A command with arguments owns its tokens: the config is the
                    # file's and the env vars' alone.
                    argv=() if command.arguments is not None else argv,
                    environ=environ,
                    hooks=self._hooks,
                    commands=self._commands.keys() if name == "serve" else frozenset(),
                ),
                checked,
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
                args=args,
            )
        )
        if result is None:
            return 0
        if isinstance(result, bool) or not isinstance(result, int):
            raise TypeError(
                f"the command {name!r} returned {type(result).__name__}: "
                "a command returns an int exit code or None"
            )
        if not 0 <= result <= 255:
            raise ValueError(
                f"the command {name!r} returned {result}: an exit code is 0 to 255"
            )
        return result
