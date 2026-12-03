"""A server for test_generate: a module-level one built from the command line, and a factory."""

from __future__ import annotations

import sys

from kubed.mcp import QuickMCP

mcp = QuickMCP("generated", argv=sys.argv[1:], distribution="kubed-mcp")
NOT_A_SERVER = 42


def make() -> QuickMCP:
    return QuickMCP("made", argv=[], distribution=None)


def broken() -> QuickMCP:
    raise AttributeError("factory trouble")
