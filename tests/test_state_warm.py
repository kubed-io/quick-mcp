"""APP-5: serving starts with FastMCP's session-state store already loaded.

FastMCP 4.2.8 warms it itself when its lifespan starts; this proves quick-mcp's
lifespan still lets it."""

from __future__ import annotations

import subprocess
import sys
import textwrap

# The modules FastMCP's _state_store imports on its first use.
STATE_MODULES = ("key_value.aio.stores.memory", "key_value.aio.adapters.pydantic")

# In a process of its own: another test may have imported the modules already. The
# lifespan is entered through the HTTP app, as uvicorn enters it, and not through
# fastmcp's Client: importing the client imports both modules.
_CHILD = textwrap.dedent(
    """
    import asyncio
    import sys

    from kubed.mcp import QuickMCP

    MODULES = {modules!r}

    mcp = QuickMCP("warm")


    @mcp.tool
    def ping() -> str:
        return "pong"


    app = mcp.server.http_app()
    before = [name for name in MODULES if name in sys.modules]
    assert not before, f"loaded before serving started: {{before}}"


    async def main() -> list[str]:
        async with app.router.lifespan_context(app):
            # No request has run: only the lifespan can have loaded them.
            return [name for name in MODULES if name not in sys.modules]


    missing = asyncio.run(main())
    assert not missing, f"not loaded while serving: {{missing}}"
    print("warm")
    """
).format(modules=STATE_MODULES)


def test_serving_starts_with_the_state_store_loaded() -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-c", _CHILD],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "warm"
