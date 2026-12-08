# 🧩 kubed-mcp

**An opinionated platform on top of FastMCP.** How an MCP server serves plugins — skills, agents, commands, rules — and the protocol details that come with it, written once and shared. 🧰

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![FastMCP](https://img.shields.io/badge/FastMCP-4-8a2be2)](https://gofastmcp.com/)

> **0.11.0.** Plugins and delivery, the gateway form, rules, config, the CLI, logging, OpenAPI and
> health, docs generation, the store, bus and inbox, and tasks are in.

---

## The whole idea, in one breath

Our MCP servers each serve plugins, and each used to settle the same protocol details by hand. `kubed-mcp` is where they are settled once. A server says *what* it serves, in names and config, and the library does *how*.

```
a server's plugins  ──▶  kubed-mcp  ──▶  FastMCP  ──▶  hosts
```

---

## 🧱 What it is

- **One way of serving plugins.** Skills, agents, commands and rules, the same way every time, whatever put them there.
- **The protocol, handled.** Modes, directory reads and the [Skills extension](https://modelcontextprotocol.io/extensions/skills/overview), where FastMCP has no support of its own yet.
- **Extension points.** Python entry points, found by name, so an implementation can live in another package.
- **The plumbing around them.** Config from a file, env vars and flags; a store, bus, inbox and tasks on Redis or memory; probes, OpenAPI, generated reference pages, a CLI and one log format.

Built on it: [Hotline](https://github.com/kubed-io/hotline/wiki), [selenium-flow](https://github.com/kubed-io/selenium-flow/wiki) and [mcp-kb](https://github.com/kubed-io/mcp-kb/wiki). Open to anyone serving plugins over MCP. The [wiki](https://github.com/kubed-io/quick-mcp/wiki) is the manual.

---

## 📦 Install

```bash
pip install kubed-mcp
```

Import it as `kubed.mcp`:

```python
import sys

from kubed.mcp import Inject, QuickMCP

mcp = QuickMCP("grid", argv=sys.argv[1:])
mcp.singleton(Grid)
mcp.add_plugin("plugin/")  # its skills, commands, agents and rules

@mcp.tool
async def navigate(url: str, grid: Inject[Grid]) -> dict: ...

mcp.run()  # TRANSPORT, HOST and PORT, or --transport, --host and --port
```

Profiles cost CPU: the [Telemetry Guide](https://github.com/kubed-io/quick-mcp/wiki/Telemetry-Guide) says how much, and how to lower it.

---

## 🤝 Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) is the loop; [AGENTS.md](AGENTS.md) is for the agents working here. MIT licensed.
