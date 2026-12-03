"""``python -m kubed.mcp.generate``: write or check a server's ``generated/``."""

from __future__ import annotations

import argparse
import asyncio
import difflib
import importlib
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .app import QuickMCP

PROG = "kubed.mcp.generate"


class _Unusable(Exception):
    """The one line saying why ``APP`` can't be used."""


def _first(exc: Exception) -> str:
    """The first line of the error's message, or its type's name."""
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0]


def _load_app(app: str, config: str | None, prog: str = PROG) -> QuickMCP:
    """The server ``module:attribute`` names, called when it isn't one already.

    While it loads, ``sys.argv[1:]`` is empty, so a module-level server built with
    ``argv=sys.argv[1:]`` reads none of this command's flags, and ``config`` is the
    ``CONFIG_FILE`` a server reading ``os.environ`` loads. Both are put back after.
    ``prog`` names the command in an error.
    """
    from .app import QuickMCP

    unusable = _Unusable(f"{prog}: {app} is not a QuickMCP or a callable returning one")
    module, colon, path = app.partition(":")
    if not colon or not module or not path:
        raise unusable
    argv, config_file = sys.argv, os.environ.get("CONFIG_FILE")
    sys.argv = argv[:1]
    if config is not None:
        os.environ["CONFIG_FILE"] = config
    try:
        try:
            found = importlib.import_module(module)
        except ModuleNotFoundError as exc:
            parts = module.split(".")
            if exc.name in {".".join(parts[: i + 1]) for i in range(len(parts))}:
                raise unusable from exc  # the target module itself is missing
            raise _Unusable(f"{prog}: {_first(exc)}") from exc
        except Exception as exc:  # the module's own load error
            raise _Unusable(f"{prog}: {_first(exc)}") from exc
        try:
            for name in path.split("."):
                found = getattr(found, name)
        except AttributeError as exc:  # the walk: no such attribute
            raise unusable from exc
        try:
            if not isinstance(found, QuickMCP) and callable(found):
                found = found()
        except Exception as exc:  # the factory's own error
            raise _Unusable(f"{prog}: {_first(exc)}") from exc
    finally:
        sys.argv = argv
        if config is not None:
            if config_file is None:
                os.environ.pop("CONFIG_FILE", None)
            else:
                os.environ["CONFIG_FILE"] = config_file
    if not isinstance(found, QuickMCP):
        raise unusable
    return found


def _settle(
    folder: Path,
    files: Mapping[str, str],
    *,
    write: bool,
    only: bool,
    prog: str,
    regenerate: str,
) -> int:
    """Write ``files`` into ``folder``, or check that it holds exactly them.

    Writing never reads what is there. Checking returns 0 when every file matches, 1
    (a unified diff on stdout, the stale names on stderr) when one differs or is
    missing, or, with ``only``, when the folder holds a file that isn't in ``files``,
    and 2 when one can't be read.
    """
    if write:
        folder.mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8", newline="\n")
        return 0
    stale: list[str] = []
    for name, text in files.items():
        path = folder / name
        try:
            if not path.exists():
                stale.append(name)
                committed = ""
            else:
                committed = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            seen = f"{prog}: {path} cannot be read: {type(exc).__name__}"
            print(seen, file=sys.stderr)
            return 2
        if committed != text or not path.exists():
            if name not in stale:
                stale.append(name)
            sys.stdout.writelines(
                difflib.unified_diff(
                    committed.splitlines(keepends=True),
                    text.splitlines(keepends=True),
                    f"{name} (committed)",
                    f"{name} (generated)",
                )
            )
    if only and folder.is_dir():
        try:
            extra = sorted(p.name for p in folder.iterdir() if p.name not in files)
        except OSError as exc:
            seen = f"{prog}: {folder} cannot be read: {type(exc).__name__}"
            print(seen, file=sys.stderr)
            return 2
        stale.extend(extra)
    if stale:
        print(
            f"{prog}: {', '.join(stale)} stale: regenerate with {regenerate}",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Write or check ``openapi.yaml`` and ``config.schema.json``; the exit code."""
    parser = argparse.ArgumentParser(
        prog=f"python -m {PROG}",
        description="Write or check a server's generated/ folder.",
    )
    parser.add_argument(
        "app", metavar="APP", help="module:attribute, a QuickMCP or a factory"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="write the files")
    mode.add_argument(
        "--check", action="store_true", help="exit 1 when a file is stale"
    )
    parser.add_argument(
        "--out", default="generated", help="the folder (default generated)"
    )
    parser.add_argument(
        "--config", metavar="FILE", help="a config file to load the server with"
    )
    args = parser.parse_args(argv)
    try:
        mcp = _load_app(args.app, args.config)
    except _Unusable as exc:
        print(exc, file=sys.stderr)
        return 2
    from .openapi import OpenAPI, _json, _yaml

    api = OpenAPI(mcp)
    try:
        schema = api.config_schema()
        folder = Path(args.out)
        if "$id" in schema and not folder.is_absolute():
            # the file's raw URL names the folder it is committed in
            where = folder.as_posix().removeprefix("./").rstrip("/") or "generated"
            schema["$id"] = schema["$id"].replace(
                "/HEAD/generated/", f"/HEAD/{where}/"
            )
        files = {
            "openapi.yaml": _yaml(asyncio.run(api.written())),
            "config.schema.json": _json(schema),
        }
    except ValueError as exc:
        print(f"{PROG}: {_first(exc)}", file=sys.stderr)
        return 2
    return _settle(
        Path(args.out),
        files,
        write=args.write,
        only=True,
        prog=PROG,
        regenerate=f"python -m {PROG} {args.app} --write",
    )


if __name__ == "__main__":
    sys.exit(main())
