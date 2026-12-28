# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!--
  These ARE the release notes. One SHORT line per entry, written for a user —
  never a paragraph. Say what someone can now do, not how it was built and not
  why. Only **BREAKING:** may stretch. Internal work — CI, refactors, tests,
  types, docs — usually earns no line at all, and never more than a terse one.
  Deeper detail lives in AGENTS.md or the PR, not here.

  A version may open with a short preamble above its first heading, framing the
  release as a whole. That is prose, and the "never a paragraph" rule does not
  reach it — it is about the entries.

  ONLY EVER EDIT THE [Unreleased] SECTION. Every section below it carries a
  version number and is IMMUTABLE — those notes shipped with a release and must
  never be reworded, reordered, or removed. Add new work under [Unreleased].
  publish.yml (duplocloud/version-bump) rolls [Unreleased] into a dated version
  section at release time. See CONTRIBUTING.md / AGENTS.md.
-->

## [Unreleased]

### Added

- `mcp.serve_bundles()` serves each plugin as a zip that Claude Code installs locally.
- Each library is a Claude Code marketplace, served by `mcp.serve_bundles()`, to add by URL and install from.

## [0.19.2] - 2026-12-28

### Fixed

- Two plugins with a prompt of the same name are both served: the later one's is
  `<name>@<plugin>`, as an agent's is, and no longer costs the whole plugin.

## [0.19.1] - 2026-12-28

### Fixed

- Reading a folder's own address no longer adds a metrics series per skill: it is labelled as its
  `_index.md` is, and its span keeps the address you sent.

## [0.19.0] - 2026-12-28

### Added

- claude.ai (`claude-ai`) and Gemini on the web (`gemini-web`) are known clients and get the
  resource tools without asking, and Antigravity is known by its user agent too.
- `mcp.describe_resource_tools` says what `list_resources` and `read_resource` are for in your
  server.
- A client that shows its model no instructions, such as Gemini on the web, finds the server's
  instructions in `read_resource`'s description.

### Changed

- Read a folder's own address to get its `_index.md`, and attach a listed folder in claude.ai.
- **BREAKING:** `kubed.mcp.skills.NameTheIndex` is `ReadTheIndex`, and `FolderNotFound` is gone.

## [0.18.2] - 2026-12-27

### Changed

- A `Connections.read` rule also judges the real path of the file a `file://` URL opens, and a FIFO or device is refused.

## [0.18.1] - 2026-12-27

### Fixed

- `heartbeat` no longer hangs on Python 3.11 when the block ends right after `beat.now()`.

## [0.18.0] - 2026-12-27

### Added

- Write a config value as `env://NAME` or `file://PATH`; a secret behind a file follows the file when it changes.
- Register a backend with `mcp.add_connection(prefix, settings=..., provider=...)`, find it by URL with `Connections`, and read a value through a provider an installed distribution brings.

## [0.17.0] - 2026-12-26

### Added

- Sign a server in with one token: add `TokenAuth()`, set `AUTH_TOKEN`, and ask who is calling with `Inject[Principal]` or `principal()`.
- Sign callers in with JWTs from an OIDC issuer: add `OidcAuth()` and set `OIDC_ISSUER`, `OIDC_AUDIENCE` and `OIDC_JWKS_URI`.
- A server's WebSockets are checked at their handshake once sign-in is set; serve one with `public=True` to open it.

## [0.16.1] - 2026-12-23

### Fixed

- A plugin skill's row in a folder listing and in `_index.json` names its plugin, as its `resources/list` row does.

## [0.16.0] - 2026-12-23

### Added

- A plugin's `@${CLAUDE_PLUGIN_ROOT}/…` and `@${CLAUDE_SKILL_DIR}/…` lines in skill and command bodies are served with the file's text inlined, as Claude Code reads them.
- Each plugin skill names its plugin in `_meta["io.kubed/skill"]` on its `resources/list` row and Skills entry.
- An agent's `skills:` can name another plugin's skill as `<plugin>:<skill>`, resolved among the plugins each view admits.
- `to_mcp_form` serves a link to another plugin's skill file, `<plugin>:<skill>/<path>`, as that file's `skill://` address.

### Fixed

- The CLI says to put a command first when it follows the flags.
- The CLI reports a section the config refuses on one line and exits 2, with no traceback.
- `initialize` reports the server's version, the one `/health` and the OpenAPI document give, never FastMCP's.
- The CLI explains when a command belongs before the flags and reports sections missing `extra="forbid"` on one line.
- The Endpoints page's curl lines run as written: the page sets `URL` and `TOKEN`, and bodies and path parameters carry values from the schema's examples.

## [0.15.1] - 2026-12-19

## [0.15.0] - 2026-12-17

### Removed

- **BREAKING:** a rule is always on or scoped by paths. A rule with `trigger: model_decision` or `manual`, or `alwaysApply: false` and no globs, is skipped: write it as a skill or a command. `kubed.mcp.rules.TRIGGERS` is `("always_on", "glob")`.

## [0.14.0] - 2026-12-17

### Added

- Supports Python 3.15.

## [0.13.0] - 2026-12-10

### Added

- A server warns when its gateway target names one of its plugin namespaces, whose `skill://` addresses can't be read behind it.
- `mcp.route(..., body_required=False)` describes an optional request body.
- `Inbox.send(..., max_age=)` gives a message its own age limit, past which it is never taken, retaken or peeked.
- `mcp.stopping` is the server's stop event, so a route's own long poll answers when the server stops instead of holding the drain.
- `kubed.mcp.resources.duration` reads a `?wait=` value as a library read does, for a server's own routes.
- **`X-MCP-Show`** (`?show=`, `delivery.show`) lists the tools it names whatever the client can take, and never one the request may not call.
- **`Command(..., arguments=)`** gives a CLI command options and subcommands of its own, parsed by `argparse` into `Invocation.args`, while the config loads from its file and env vars.

### Changed

- Requires FastMCP 4.2.8, which loads its session-state store when it starts, so quick-mcp no longer warms it.
- A tool's error names this server's addresses in the gateway's prefix, as its result does.

### Fixed

- `kubed.mcp.docs` writes the fields of a list's items, a map's values and every union member on `Configuration.md`, and each route's parameters on `Endpoints.md`.
- `kubed.mcp.docs` writes a tool's model argument's fields on `Tools.md`, with its list items', map values' and every union member's.
- A library hook's failure is logged with URL userinfo and the `token`, `username` and `*password` query values masked.
- The boot line and a failed read's log lines also mask the `access_token`, `api_key`, `key` and `sig` query values, a long token after `/token/` or `/key/` or in `/bot<id>:<token>`, a schemeless `user:password@host`, and a `Bearer` token.
- A library or plugin address reads with its scheme in any case (`NOTES://…`), where a templated one was an internal error.

## [0.12.0] - 2026-12-09

### Added

- `kubed.mcp.resources`: a server declares a resource library, one scheme with its items and specials answered per request, and adds it with `mcp.add_library` or an entry point.
- A library's collections read as folders, with `_index.md`, `_index.json` and `resources/directory/read`, and `special(..., listed=False)` keeps a special out of them.
- `Inbox.peek` lists a box's messages without taking them, and `Inbox.pending` lists the ids a reader holds.
- Behind a gateway prefix, a library's addresses read with it and are written with it in its indexes, its text, tool results, tool descriptions and instructions; `resource_link` builds a tool-result link that carries it.
- A library's collections, fixed items, listed specials and templates are listed (an unlisted special is not), `completion/complete` offers a template's values from its collection, and `python -m kubed.mcp.docs` writes a `Resources.md` page for a server with a library.
- A library's `Entry(..., meta={...})` reaches its row's `_meta` in `_index.json` and `resources/directory/read`.
- A library hook may return a `ResourceContent` or `ResourceResult`, served with its own media type.
- `NotFound("reason")` from a library hook puts its reason in the miss the client reads.
- A query on a library address is a miss that says the address takes no query.
- A library item declared with `item(..., waits="<method>")` long-polls on `?wait=30s` (`ms`, `s`, `m`), cut to the library's `wait_cap` (30 s), through `resources/read` and `read_resource`.
- `kubed.mcp.client.current()` and `Inject[Client]` name the calling client (`claude`, `codex`,
  `gemini`, `antigravity`, `vscode`, `cursor`) from an explicit `X-MCP-Client`, its `clientInfo`
  or its `User-Agent`.
- `Resolved.client`, the same `Client`, for an instructions fn.
- The request's span carries `mcp.client.name`, `mcp.client.raw_name`, `mcp.client.version` and
  `kubed.client.source`.
- A `Go-http-client` or `node` User-Agent is guessed as `antigravity` or `gemini` (`source` is
  `user_agent`), only when the request carried no `clientInfo` but a gateway's.
- `mcp.add_client` and `mcp.ignore_client` add to the table of known clients.
- Every leading part of a plugin's namespace is a folder of its prompts, agents and rules: `prompt://superpowers/_index.json` lists `superpowers/ultrapowers`.
- A plugin prompt's `prompts/list` row carries its `prompt://` address and `uriTemplate` in `_meta["io.kubed/prompt"]`, and an agent's `agents/list` card and `agents/get` carry its `agent://` address in `_meta["io.kubed/agent"].uri`.
- A plugin prompt's address reads rendered with `?arguments=<JSON>` (`prompt://kit/greet.md?arguments={"who":"x"}`), through `resources/read` and `read_resource`, as `prompts/get` renders it.

### Fixed

- A library miss is no longer logged as an error, and a library whose folders cannot be bound is not half-added.

### Changed

- Behind a gateway prefix, a `skill://`, `prompt://`, `agent://` or `rule://` address in a tool's result text, its `ResourceLink`s and its description carries the prefix, as a library's does.
- A client named by `?client=vscode`, as well as by its `clientInfo`, now gets the VS Code resource
  tools.
- VS Code sending an explicit other name (`?client=foo`) no longer gets `resources off`.
- A plugin is refused when a prompt, agent or rule folder it makes is a file of a plugin in its set, or one of its files is such a folder.
- An escaped `/` (`%2F`) in a plugin or library address's query or fragment no longer makes it resolve to nothing; in its path it still does.

## [0.11.0] - 2026-12-08

### Added

- `kubed.mcp.queue.Inbox`: messages for one named reader, kept until acknowledged, on the store's engine, with `size()` to count them; boxes expire with a ttl.

### Fixed

- `Bus` timeouts and `Store` ttls too large for a float are a `ValueError`, not an `OverflowError`.

## [0.10.2] - 2026-12-06

### Changed

- FastMCP 4.2.7 or later is required.

### Fixed

- A URL's credentials stay out of FastMCP's resource error log, and out of the boot line and the telemetry start line when its `@` is written `%40`.

## [0.10.1] - 2026-12-06

### Changed

- **BREAKING:** with server.openapi on, a server's own route on /openapi.yaml, /openapi.json or /config.schema.json fails the start (set OPENAPI=false to serve your own), as one on /health, /started or /ready has since 0.9.0.
- FastMCP is held below 4.2.7 until kubed-mcp adopts it.

### Fixed

- **OpenTelemetry starts again with OpenTelemetry 1.46**, which the `telemetry` extra now requires.
- A broken OpenTelemetry install is logged as an error naming the missing module, not as the `telemetry` extra not being installed.

## [0.10.0] - 2026-12-04

### Added

- `Redis`: one `redis` section (`REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`, `REDIS_USERNAME`, `REDIS_PASSWORD`, `REDIS_SSL`) and an injectable `Redis` that gives async, subscriber and sync clients.
- `mcp.store_prefix` is the one base prefix everything a server keeps starts from.
- `mcp.openapi_servers(...)` gives a server mounted under a path its OpenAPI `servers`.
- `/health` reports the store's engine and prefix, and `/ready` pings a Redis store.

### Changed

- **BREAKING:** `serving:` is `server:`, and `serving.transport` is the top-level `transport` (still `stdio` by default): a server that restated it as `http` drops that, and its image sets `TRANSPORT=http`. `ServingSettings` is `ServerSettings`, and the hook key `serving` is `server`.
- **BREAKING:** `store.url` and `STORE_URL` are replaced by `store.engine` (`STORE_ENGINE`, `memory` or `redis`) and the `redis` section, and a leftover `STORE_URL` fails the boot; the `rediss` engine is gone, TLS is `redis.ssl`.
- **BREAKING:** the `openapi` section is `server.openapi` (`OPENAPI`, `--openapi`), a boolean; `OPENAPI_ENABLED`, `OPENAPI_TITLE`, `OPENAPI_DESCRIPTION` and `OPENAPI_SERVERS` are gone and fail the boot. `OpenAPISettings` and the hook key `openapi` are gone: hook `server`.
- **BREAKING:** the `tasks` section (`TasksSettings`), its six `TASKS_*` variables and its `--tasks-*` flags are gone, and a leftover variable fails the boot: pass `TasksComponent(concurrency=, check_interval=, execution_ttl=, encryption_key=)`. Tasks always run on the store's engine, `memory` or `redis`, and Docket is named `<prefix>-tasks`.
- **BREAKING:** the `health` section and its `HEALTH_*` variables are gone, and a leftover one fails the boot: pass `HealthComponent(ready_timeout=, ready_ttl=)` from `kubed.mcp.health` in `components=` to change the timings. `HealthSettings` and the hook key `health` are gone.
- **BREAKING:** `Store(...)` and `Bus(...)` take an `Engine`, not a URL. A distribution's `stores.mcp.kubed.io` engine is built by the container and gives `client()` and `subscriber()`, `remote` and `where`, in place of `schemes`, `closes` and `open(url)`.

## [0.9.0] - 2026-12-03

### Added

- A plugin's `rules/*.md` are served at `rule://<namespace>/<file>`, with folders and indexes.
- **Rules:** `rules/list` and `rules/get` (`io.kubed/rules`) list a plugin's rules with their trigger and globs, in every mode; `X-MCP-Listed: rules` lists them as resources.
- **Store:** Inject[Store] keeps a server's state by key, in memory or in Redis (STORE_URL), with compare-and-set updates and sliding expiry; install kubed-mcp[store].
- **Bus:** Inject[Bus] publishes, listens and waits on the store's URL, in the process or across replicas on Redis, and notify=True on the Store's writes wakes a Bus.wait_for.
- **Container:** await mcp.resolve(T) hands a route handler, a component's start or a worker the server's singletons.
- **Tasks:** TasksComponent runs MCP tasks and the server's Docket work on the store's URL, with before_drain, request values carried into the worker, and Inject[Docket].
- **Tasks:** `async with heartbeat(ctx, message=...)` keeps a long tool call alive with progress reports, every 15 s by default.
- **OpenAPI:** declare routes with mcp.route and the server serves its OpenAPI document and config schema.
- **Generated files:** python -m kubed.mcp.generate writes and checks a server's generated/openapi.yaml and config.schema.json.
- **Probes:** every server answers /started, /health and /ready from what its components report; a server that serves its own /health, /started or /ready drops it: the built-in answers, and the server reports through a component's health().
- **Docs:** python -m kubed.mcp.docs writes and checks a server's Tools, Configuration and Endpoints wiki pages.
- **One log format and level for every server**: the logging section (LOG_LEVEL, LOG_FORMAT, LOG_LEVELS, LOG_CLIENT_LEVEL), uvicorn's lines included, with `mcp.logs` (`Logs`) to hold or quiet a logger. `LoggingSettings` and `ConfigError` are new public names.
- **kubed.mcp.Cli, a server's whole entrypoint**: serve, schema and check, --help from the config, --version, fixed exit codes, and commands from components. `Cli`, `Command`, `Refused` and `Component.commands` are new public names, and `kubed.mcp.cli.Invocation` is what a command is given.
- **Entry points:** mcp.add_group(Group(...)) injects Implementations[Base], so an installed distribution adds an implementation by name or URL scheme; the store's engines (stores.mcp.kubed.io) and plugin loaders (loaders.mcp.kubed.io) are groups.
- **Entry points:** Group.add adds, replaces and removes an implementation in a test, and Group.union types a config field by its implementations' models.

### Changed

- Behind a gateway prefix a `skill://` address in served text is written `skill://<target>/…`, as agentgateway 1.8 lists it; `kb+skill://` still reads, and `prompt://`, `agent://` and `rule://` keep `<target>+`.
- **BREAKING:** a plugin's prompt and agent files are at `prompt://` and `agent://`; `prompts://` and `agents://` no longer read.
- **BREAKING:** `serving.log_level` is gone: set `logging.level` (`LOG_LEVEL`, `--log-level`, a `logging:` file key). `run()` sets logging up as the new `logging` section says, gives uvicorn `log_config=None` so its lines take the server's handler and format, and refuses `log_level` and a `uvicorn_config` holding `log_config` or `log_level`. `QuickMCP(client_log_level=...)` is now a `TypeError`: use `logging.client_level` (`LOG_CLIENT_LEVEL`).
- uvicorn's access line and httpx's request lines now log only at DEBUG (they are traffic loggers, held at `max(WARNING, level)`), so a default server writes no line per request. Keep them with `LOG_LEVELS={"uvicorn.access":"INFO"}`.

### Fixed

- **Container:** a factory's return annotation is never evaluated, so a factory defined inside a function may name a type imported there.
- SIGTERM is a clean stop: every component's stop runs before the process exits (it used to die with -15 first).
- The boot line writes a URL's credentials as ***.

## [0.8.0] - 2026-11-28

### Added

- Profiles carry `service_repository` and `service_git_ref` from `SERVICE_REPOSITORY` and `SERVICE_GIT_REF`, so Pyroscope opens a frame's source at the image's commit.
- **`python -m kubed.mcp.pyroscope`** writes a server's `.pyroscope.yaml` from inside its image, and `--check` fails CI when the committed one is stale.

## [0.7.1] - 2026-11-28

### Fixed

- A newly started server keeps answering, health checks included, while it builds what its first clients are served.

## [0.7.0] - 2026-11-27

### Changed

- **BREAKING:** on a `QuickMCP`, `skills/list` lists skills only under `X-MCP-Via: extension`; the default `mcp` lists them as resources alone, and `local` lists only the server's own.
- `X-MCP-Via: extension` lists the plugins' prompts.

### Fixed

- A delivery value thousands of digits long is ignored with a warning instead of failing the request.

## [0.6.1] - 2026-11-27

### Added

- Garbage-collection counts and pause times, per generation, are in the metrics.

### Fixed

- A session's first request no longer stalls ~2 s while FastMCP's state store loads.

## [0.6.0] - 2026-11-27

### Added

- Cap listed skills with `X-MCP-Max`, `?max=` or `delivery.max` (`all` for no cap); `Delivery` gains `max`, and `Resolved.skills` says how many were listed and cut.
- A plugin view may be async, so it can wait on I/O without holding the event loop.
- Call metrics time listings: `tools/list`, `resources/list`, `resources/templates/list`, `prompts/list`, `skills/list`, `agents/list` and `server/discover`.

### Changed

- Skill, prompt and agent file reads are charted by pattern, library and plugin, not one series per file.
- `skills/list` and `resources/list` show at most 100 skills by default; set `delivery.max: all` to list them all.
- `run()` refuses `uvicorn_config['timeout_graceful_shutdown']`; set `serving.graceful_timeout` (15 s by default) instead.

### Fixed

- `resources/directory/read` results carry `resultType: "complete"`, as SEP-2640 has them.
- A plugin no longer logs a warning for each `SKILL.md` that isn't one of its skills, such as a sibling plugin's in a shared `skills/` folder.
- A server that stops with clients connected ends their listen streams cleanly and gives in-flight calls 15 s (`serving.graceful_timeout`).
- A request whose plugin view or build fails answers `-32603` on every protocol; raise an `MCPError` to send your own.

## [0.5.2] - 2026-11-27

### Changed

- A skill's hidden files and folders (names starting with `.`) are no longer served, and the rest of the skill is.

## [0.5.1] - 2026-11-26

### Fixed

- Listing resources on a server with many skills no longer stalls it.

## [0.5.0] - 2026-11-26

### Added

- Load a server's config before building it with `load_config()`, and build the server from that load with `QuickMCP(loaded=...)`.

## [0.4.4] - 2026-11-26

### Changed

- The telemetry start line shows where each OTLP exporter sends, as host and port.

## [0.4.3] - 2026-11-26

### Fixed

- A `subscriptions/listen` stream no longer shows as a server span lasting as long as the stream.

## [0.4.2] - 2026-11-26

### Fixed

- A plugin set a view serves is what that same request reads, not the next one.

## [0.4.1] - 2026-11-26

### Added

- `kubed.mcp.gateway.unprefixed(uri, prefix)` takes a gateway prefix off an address.

### Changed

- `skills/get` and `resources/directory/read` resolve `.` and `..` segments as `resources/read` does, on a direct connection as well as behind a gateway.

## [0.4.0] - 2026-11-26

### Added

- **Config sections:** declare pydantic sections with `@config("key")`, register them with `QuickMCP(sections=...)`, inject each with `Inject[Section]`, and write the whole config's JSON Schema with `config_schema()`.
- **Config from a file, env vars and flags:** `QuickMCP(argv=sys.argv[1:])` loads one YAML file (`CONFIG_FILE` or `--config-file`) and the env var and flag each `Field(env=..., arg=...)` names; a test passes `environ=`.
- Type a config secret `SecretStr`, `SecretBytes` or `Secret[T]` and read it with `get_secret_value()`, and mark a field `NoDecode` to get its env var or flag as raw text.
- `mcp.config_sources` says which source set each config item, and quick-mcp never shows a secret in its own errors, logs or dumps.
- **Components:** subclass `Component` and pass `QuickMCP(components=[...])` to give part of a server its own config section, its objects in the container, and a start and stop around serving.
- Every server has the built-in config sections `serving`, `telemetry` and `delivery`, set by `TRANSPORT`, `HOST`, `PORT`, `LOG_LEVEL`, `TELEMETRY_*` and `DELIVERY_*` or their `--` flags; subclass `ServingSettings`, `TelemetrySettings` or `DeliverySettings` to change one.
- `QuickMCP(hooks={"serving": fn})` builds a built-in's section from the server's own config, in place of its env vars, flags and file keys, and `config_schema(hooked=["serving"])` writes that server's schema.
- Set `mcp.auth` after construction, until the server starts serving.
- At start, telemetry logs one line naming the signals that started and where they go, or `telemetry: off`.
- With `otel` on, a log line written inside a span ends with `trace_id=… span_id=…`, so Loki can link it to its trace.
- An unreachable Pyroscope is logged once, and so is its recovery: the server checks it on the push interval.
- Call metrics include `resources/read`, labelled by `mcp.resource.template`.

### Changed

- **BREAKING:** `QuickMCP(config=...)` now takes the config's values, a mapping or section instances, and the config's classes go in `sections=`. The loaded config is `mcp.config`, injectable as `Config` or by section, and no longer as `type(config)`.
- **BREAKING:** `run()` takes no serving settings, `run(port=...)` is a `TypeError`, and `Serving` is gone: set `serving` in the config (`TRANSPORT`, `--port`, a `serving:` file key) or through `hooks={"serving": ...}`; `run()` applies `serving.log_level` to the root logger.
- **BREAKING:** `Telemetry` is gone: a server reads telemetry's settings with `Inject[TelemetrySettings]`.
- **BREAKING:** `TelemetrySettings.profiles` is a `SecretStr`: read it with `get_secret_value()`.
- **BREAKING:** the config's boot line is logged when the server starts, not when `QuickMCP(...)` is built.
- **BREAKING:** `serving`, `telemetry` and `delivery` are the built-ins' keys and their env vars and flags are taken: a server's own section there must subclass the built-in's class, and its own `PORT`, `HOST`, `TRANSPORT`, `LOG_LEVEL`, `TELEMETRY_*` or `DELIVERY_*` clashes unless it hooks that built-in.
- **BREAKING:** a config's `delivery.listed` is a comma string, `skills,prompts`, not a list.
- **BREAKING:** a section subclass that redefines a field with an `env` or `arg` must restate them in its `Field(...)`, or the config is refused with a `TypeError`.

## [0.3.0] - 2026-11-25

### Added

- **`kubed-mcp[telemetry]` and `TelemetrySettings`:** set `telemetry.profiles` to push CPU and memory profiles to Pyroscope.
- **`telemetry.otel`:** export traces through the standard `OTEL_*` variables, linked to profiles and to log lines.
- **Call metrics with `telemetry.otel`:** each tool call and prompt render, per name, pushed over OTLP or scraped with `OTEL_METRICS_EXPORTER=prometheus`.
- A server's config module can import `kubed.mcp.TelemetrySettings` without loading FastMCP.

## [0.2.0] - 2026-11-25

### Added

- `add_plugin(…, manifest=entry)` and `read_plugin(root, manifest=…)` merge a marketplace entry with `plugin.json` as Claude Code does.
- `Plugin.skipped` names each skill, command and agent file a plugin does not serve, and why.
- `mcp.plugin_set()` and `mcp.serve(set)` swap a whole set of plugins at once, counted by `mcp.generation`.
- `mcp.plugin_view(fn)` serves each request only the plugins its view admits.
- `mcp.add_rewriter(fn)` rewrites the text a server serves, with digests that match.
- `to_mcp_form` rewrites `${CLAUDE_PLUGIN_ROOT}`, `${CLAUDE_SKILL_DIR}` and `<plugin>:<skill>` as `skill://` addresses.
- A server's own `file` loader replaces the built-in one.
- A server behind a multiplexing gateway takes its `X-MCP-Resource-Prefix` (or `?prefix=`) off the addresses clients send and writes it into the text it serves.
- `kubed.mcp.gateway.prefix()` and `prefixed(text, prefix)` prefix a server's own text the same way.
- `mcp.command_reader(fn)` reads a server's own command dialects as prompts.
- Same-named agents from two plugins are both served, the later as `name@plugin`.
- `Plugin.agent_files` gives each agent's file and whether it was renamed.
- `mcp.agent_meta(fn)` adds a server's own `_meta` to `agents/get`.
- A Copilot prompt file, `x.prompt.md`, is served as the prompt `x`.
- Each prompt and agent a plugin serves reads as markdown at `prompts://` and `agents://`, with folder indexes.
- `QuickMCP(…, header_prefix="Kb")` reads every `X-MCP-*` header as `Kb-*` too, the server's own name winning.
- `X-MCP-Listed` (or `?listed=`) chooses which of skills, prompts and agents `resources/list` shows, and a config's `delivery` sets the default.
- `X-MCP-Resources: off` (or `?resources=off`) lists read-only `list_resources` and `read_resource` tools for clients that cannot read resources.
- `mcp.binary_pointer(fn)` tells `read_resource` where a binary's link is listed.
- `X-MCP-Via: extension` or `local` (or `?via=`) stops listing what a client's hook or local install already has, while every read still answers.
- `mcp.delivery_default(fn)` sets a client's delivery defaults from its `clientInfo`.
- VS Code clients get `list_resources` and `read_resource` with no header sent.
- `mcp.instructions(fn)` writes a server's instructions per request, from what the client sent.
- `initialize` and `server/discover` results report what the server resolved, in `_meta["io.kubed/delivery"]`.

### Changed

- A `skill://`, `prompts://` or `agents://` address holding an escaped `/` (`%2F`) now fails as a missing one does.
- `resources/read` resolves `.` and `..` segments in a `skill://`, `prompts://` or `agents://` address.
- Under a namespace, prompt and agent names are prefixed with its first segment only.
- A skill's JSON, YAML, TOML and script files read as text, and rewriters and the gateway prefix reach them.
- A plugin is refused when its namespace would sit inside another plugin's skill, or one of its skills would hold another plugin's namespace.
- `prompts://` and `agents://` belong to the plugins: a server's own resource there, or a second plugin's prompt at one address, is refused.
- A plugin is refused beside a server's own `list_resources` or `read_resource` tool, and the other way round: the plugin layer serves both.

## [0.1.2] - 2026-11-23

### Added

- `mcp.websocket_route(path, endpoint, name=)` serves a WebSocket beside the custom routes.
- `await mcp.get_tool(name)` is the tool as registered, not as `list_tools` shows a caller.
- `request_values(request)` reads a given Starlette request, such as a custom route's.
- `kubed.mcp.skills.SkillFileResource`, the resource a skill's file is served as, for a provider that tells entries from files.

## [0.1.1] - 2026-11-23

### Changed

- A plugin's agents and commands are read at any depth, each folder a `_` segment of the name, as Claude Code reads them: `commands/db/migrate.md` is `db_migrate`; a skill is one folder below `skills/`.

### Fixed

- A manifest's `skills` key adds to the default `skills/` scan instead of replacing it.

## [0.1.0] - 2026-11-23

### Added

- **`QuickMCP`:** build a FastMCP server in a factory, and serve it from its config with `run()`.
- **`Inject[T]`:** a tool, resource or prompt takes an object the container builds, kept out of its schema.
- Singleton, session and transient lifetimes, with async factories, ordered teardown and `override` for tests.
- `mcp.singleton(T, instance=obj)` hands the container an object built before the server starts.
- `mcp.custom_route` and `mcp.add_transform`, FastMCP's own, straight on `QuickMCP`.
- Import FastMCP's names from `kubed.mcp`, `kubed.mcp.protocol` and `kubed.mcp.auth`, the same objects under one pin.
- `request_values()` reads a request's query parameters and headers, every value a list.
- `kubed-mcp[tasks]` installs FastMCP's background tasks.
- `kubed.mcp.skills` serves a catalogue of Agent Skills strictly, each listed by its `SKILL.md` alone, nested paths included.
- A served skill's folders read as directory resources, with `_index.json` and `_index.md` beside each.
- The Skills extension answers handshake-era clients too, and `AdvertiseLegacyExtensions` declares an extension in a legacy `initialize`.
- **`mcp.add_plugin(address, namespace=None)`:** serve a Claude-format plugin's skills, commands and agents in one call.
- Commands are served as MCP prompts, with declared arguments and strict `{{ name }}` placeholders.
- Agents are served through the agents extension, `agents/list` and `agents/get`.
- `mcp.add_loader()` registers a `PluginLoader` for another address scheme; local folders and `file://` work out of the box.
- Plugins added under one namespace merge, and a clash is refused.

### Changed

- Needs FastMCP 4.2 or later.

## [0.0.2] - 2026-11-20

## [0.0.1] - 2026-11-20

### Added

- Repository started: a skeleton with no code yet.
