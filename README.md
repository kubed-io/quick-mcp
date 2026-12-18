# 🧩 kubed-mcp

**Plugins in, MCP out.** kubed-mcp is a Python library for building [MCP][] servers on
[FastMCP][]. Hand it a [Claude Code][] plugin folder and its skills, commands, agents and rules
reach every MCP client, including the ones that only call tools. Around that comes the plumbing a
server needs in production: one config, state on [Redis][], probes, an [OpenAPI][] document, a CLI
and telemetry. 🧰

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/kubed-io/quick-mcp/blob/main/LICENSE)
[![FastMCP](https://img.shields.io/badge/FastMCP-4-8a2be2)](https://gofastmcp.com/)

---

## 🧩 Serve a plugin folder

You already write skills, slash commands, subagents and rules for Claude Code. Put them in a
plugin folder, as Claude Code lays one out, and one line serves all of it from your server:

```text
plugin/
  skills/release-notes/SKILL.md
  commands/summarise.md
  agents/reviewer.md
  rules/markdown-style.md
```

```python
mcp.add_plugin("plugin/")
```

Each skill becomes a `skill://` resource, each command an MCP prompt a person picks from their
client's menu, each agent an entry on `agents/list`, and each rule a `rule://` resource with its
trigger. Rules written in Claude Code's, [Cursor][]'s or [Copilot][]'s format all work.
A plugin can also live somewhere else: register a loader for a scheme of your own, such as a git
or [WebDAV][] one, and `add_plugin` takes its addresses too.

📖 [Serving plugins][wiki-serving-plugins] · [Plugins spec][wiki-plugins] · [Rules spec][wiki-rules]

---

## 🪞 Every client gets what it can read

A skill is something an agent reads, so it is a resource. Plenty of clients only call tools, such
as [VS Code][] and a background subagent. For them the server lists two tools, `list_resources` and
`read_resource`, over the same material. A client asks with a query parameter or a header, and
VS Code gets them without asking. `listed` adds prompts, agents or rules to the resource listing:

```text
http://127.0.0.1:8000/mcp?resources=off
http://127.0.0.1:8000/mcp?listed=skills,prompts
```

A client that speaks the [MCP Skills extension][Skills extension] gets `skills/list` instead, with
a SHA-256 digest for every file a skill ships. You write none of this: it follows from the plugin.

📖 [Reaching every client][wiki-reaching-clients] · [Delivery spec][wiki-delivery] ·
[Skills spec][wiki-skills]

---

## ⚙️ One config from a file, env vars and flags

Write your settings as a [Pydantic][] class and name each field's env var and flag. Your server
then reads them from a YAML file, the environment or the command line, prints `--help` from them,
serves their JSON Schema and logs one line saying where each value came from. A tool asks for the
section by type:

```python
from pydantic import BaseModel, ConfigDict

from kubed.mcp import Field, Inject, config


@config("greeter")
class Greeter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    greeting: str = Field("Hello", env="GREETING", arg="--greeting")


@mcp.tool
def greet(name: str, settings: Inject[Greeter]) -> str:
    return f"{settings.greeting}, {name}!"
```

Start the server through `Cli`, which builds it from the loaded config, and it gains `check` and
`schema` commands beside `serve`:

```text
$ GREETING=Hi python server.py check
config: greeter.greeting="Hi" (env GREETING)
```

A value marked sensitive never appears in that line. A config error prints one line and exits 2,
so a pod's log says what is wrong.

📖 [Configuring a server][wiki-configuring] · [Config spec][wiki-config] · [CLI spec][wiki-cli]

---

## 🗄️ State on Redis, or in memory while you develop

Ask for a `Store` in a tool and you get records by key, with expiry and an atomic compare-and-set.
Beside it sit a bus that tells listeners something changed, an inbox that holds messages until a
reader acknowledges them, and [MCP tasks][MCP tasks] for tools that take a while. They all run in
memory by default, and on Redis when one variable says so.

```python
@mcp.tool
async def visit(page: str, store: Inject[Store]) -> int:
    """Count a visit to a page and return the total."""
    return await store.update(f"visits:{page}", lambda n: (n or 0) + 1, create=True)
```

With a Redis listening on localhost, this run keeps the counts across restarts:

```sh
STORE_ENGINE=redis REDIS_HOST=localhost python server.py
```

Every key sits under the server's name, so servers that share one Redis never see each other's
keys. These need the `store` extra, and tasks the `tasks` extra, both under Install below.

📖 [Keeping state][wiki-keeping-state] · [Store][wiki-store] · [Bus][wiki-bus] ·
[Queue][wiki-queue] · [Tasks][wiki-tasks]

---

## 🩺 Ready for Kubernetes

Run a server over HTTP and it answers three probes with no code from you: `/started`, `/health`
and `/ready`, for a [Kubernetes][] pod's startup, liveness and readiness checks. Declare an HTTP
route with `mcp.route` and it lands in the OpenAPI document the server serves at `/openapi.yaml`,
beside the config's schema at `/config.schema.json`.

One command writes your wiki's Tools, Configuration and Endpoints pages from the server itself,
and `--check` fails CI when they fall behind:

```sh
python -m kubed.mcp.docs server:mcp --write --wiki wiki
```

Every log line has one format, uvicorn's included. With the `telemetry` extra, one setting sends
profiles to [Pyroscope][] and another turns on [OpenTelemetry][].

📖 [HTTP surface guide][wiki-http-surface] · [Telemetry guide][wiki-telemetry-guide] ·
[Health spec][wiki-health] · [Logging spec][wiki-logging]

---

## 🏗️ Three servers run on it

kubed-mcp is the layer under three published MCP servers, each using a different part of it:

- [selenium-flow][], a browser on your [Selenium Grid][] for agents: its skills plugin, the CLI,
  the store and resource libraries for its flows.
- [mcp-kb][], [Agent Skills][] and prompts from git, WebDAV and plugin marketplaces: plugins, loaders
  and skills.
- [Hotline][], which puts agents in touch over MCP and [A2A][]: the store, the bus, the inbox and
  tasks.

---

## 📦 Install

It needs Python 3.11 or later.

```sh
pip install kubed-mcp
```

Import it as `kubed.mcp`. Three extras add what the base install leaves out:

| Extra | Adds | For |
|---|---|---|
| `store` | the Redis client and the in-memory engine | `Store`, `Bus`, `Inbox` |
| `tasks` | FastMCP's tasks and [Docket][] (includes `store`) | `TasksComponent` and `task=True` tools |
| `telemetry` | pyroscope-io and OpenTelemetry | profiles, traces and metrics |

Quote the brackets, since zsh reads them as a pattern:

```sh
pip install "kubed-mcp[store,tasks,telemetry]"
```

---

## 🚀 Quick start

Make a folder with this `server.py`:

```python
import sys
from pathlib import Path

from kubed.mcp import QuickMCP

mcp = QuickMCP("notes", argv=sys.argv[1:])
mcp.add_plugin(Path(__file__).parent / "plugin")


@mcp.tool
def word_count(text: str) -> int:
    """Count the words in a piece of text."""
    return len(text.split())


if __name__ == "__main__":
    mcp.run()
```

Give it one skill, then start it over HTTP:

```sh
mkdir -p plugin/skills/release-notes
cat > plugin/skills/release-notes/SKILL.md <<'EOF'
---
name: release-notes
description: Write release notes from a list of merged pull requests.
---
Group the changes under Added, Changed and Fixed, one line each.
EOF
python server.py --transport http --port 8000
```

`curl http://127.0.0.1:8000/health` answers `"status":"ok"`, and your MCP client finds the tool and
the skill at `http://127.0.0.1:8000/mcp`. Without `--transport`, the server speaks stdio, for a
client that starts it. It listens on 127.0.0.1 unless you pass `--host 0.0.0.0`, which a container
needs.

📖 [Getting started][wiki-getting-started] builds this server step by step and connects it to
Claude Code.

---

## 🧭 Where next

- [The wiki][wiki] starts at [Getting started][wiki-getting-started], then a guide per feature.
  [The spec][wiki-spec] holds the exact rules, one page per area.
- See it in use in [selenium-flow][], [mcp-kb][] and [Hotline][].
- To change kubed-mcp, start with [CONTRIBUTING.md][contributing], then [AGENTS.md][agents].
- Questions and bugs go to [the issues][issues]. What changed is in [the changelog][changelog].

---

## 🔗 References

- [Model Context Protocol][MCP], the protocol the servers speak
- [FastMCP][], the Python framework underneath
- [MCP Skills extension][Skills extension] and [MCP tasks][], two protocol extensions it handles
- [Claude Code][], whose plugin layout it reads, and [Agent Skills][], the skill format
- [Cursor][] and [Copilot][], whose rule formats it reads
- [VS Code][], a client that only calls tools
- [WebDAV][], one place a loader of your own can fetch plugins from
- [Pydantic][], which the config is written in
- [Redis][] and [Docket][], where state and tasks run
- [OpenAPI][], [Kubernetes][], [Pyroscope][] and [OpenTelemetry][], for the HTTP surface and
  telemetry
- [Selenium Grid][] and [A2A][], named by the servers built on it
- [PyPI][pypi-project], where releases are published

---

## 📜 Licence

MIT. See [LICENSE][license].

[A2A]: https://a2a-protocol.org/
[Agent Skills]: https://agentskills.io/
[agents]: https://github.com/kubed-io/quick-mcp/blob/main/AGENTS.md
[changelog]: https://github.com/kubed-io/quick-mcp/blob/main/CHANGELOG.md
[Claude Code]: https://code.claude.com/docs/en/overview
[contributing]: https://github.com/kubed-io/quick-mcp/blob/main/CONTRIBUTING.md
[Copilot]: https://github.com/features/copilot
[Cursor]: https://cursor.com/
[Docket]: https://github.com/chrisguidry/docket
[FastMCP]: https://gofastmcp.com/
[Hotline]: https://github.com/kubed-io/hotline
[issues]: https://github.com/kubed-io/quick-mcp/issues
[Kubernetes]: https://kubernetes.io/
[license]: https://github.com/kubed-io/quick-mcp/blob/main/LICENSE
[MCP]: https://modelcontextprotocol.io/
[MCP tasks]: https://modelcontextprotocol.io/specification/draft/basic/utilities/tasks
[mcp-kb]: https://github.com/kubed-io/mcp-kb
[OpenAPI]: https://www.openapis.org/
[OpenTelemetry]: https://opentelemetry.io/
[Pydantic]: https://docs.pydantic.dev/
[pypi-project]: https://pypi.org/project/kubed-mcp/
[Pyroscope]: https://grafana.com/oss/pyroscope/
[Redis]: https://redis.io/
[selenium-flow]: https://github.com/kubed-io/selenium-flow
[Selenium Grid]: https://www.selenium.dev/documentation/grid/
[Skills extension]: https://modelcontextprotocol.io/extensions/skills/overview
[VS Code]: https://code.visualstudio.com/
[WebDAV]: https://datatracker.ietf.org/doc/html/rfc4918
[wiki]: https://github.com/kubed-io/quick-mcp/wiki
[wiki-bus]: https://github.com/kubed-io/quick-mcp/wiki/bus
[wiki-cli]: https://github.com/kubed-io/quick-mcp/wiki/cli
[wiki-config]: https://github.com/kubed-io/quick-mcp/wiki/config
[wiki-configuring]: https://github.com/kubed-io/quick-mcp/wiki/Configuring-a-Server
[wiki-delivery]: https://github.com/kubed-io/quick-mcp/wiki/delivery
[wiki-getting-started]: https://github.com/kubed-io/quick-mcp/wiki/Getting-Started
[wiki-health]: https://github.com/kubed-io/quick-mcp/wiki/health
[wiki-http-surface]: https://github.com/kubed-io/quick-mcp/wiki/HTTP-Surface-Guide
[wiki-keeping-state]: https://github.com/kubed-io/quick-mcp/wiki/Keeping-State
[wiki-logging]: https://github.com/kubed-io/quick-mcp/wiki/logging
[wiki-plugins]: https://github.com/kubed-io/quick-mcp/wiki/plugins
[wiki-queue]: https://github.com/kubed-io/quick-mcp/wiki/queue
[wiki-reaching-clients]: https://github.com/kubed-io/quick-mcp/wiki/Reaching-Every-Client
[wiki-rules]: https://github.com/kubed-io/quick-mcp/wiki/rules
[wiki-serving-plugins]: https://github.com/kubed-io/quick-mcp/wiki/Serving-Plugins
[wiki-skills]: https://github.com/kubed-io/quick-mcp/wiki/skills
[wiki-spec]: https://github.com/kubed-io/quick-mcp/wiki/Specification
[wiki-store]: https://github.com/kubed-io/quick-mcp/wiki/store
[wiki-tasks]: https://github.com/kubed-io/quick-mcp/wiki/tasks
[wiki-telemetry-guide]: https://github.com/kubed-io/quick-mcp/wiki/Telemetry-Guide
