# AGENTS.md

Agent context for `kubed-mcp`. Read this before working in this repo.

A Python library, published on PyPI as `kubed-mcp` and imported as `kubed.mcp`: an opinionated
platform on top of FastMCP that mcp-kb and selenium-flow share. It owns how a server serves plugins
(skills, agents, commands, rules), the MCP protocol details that come with it, and the extension points
loaded through Python entry points. As of 0.11.0 it also gives a server its config, telemetry,
delivery and gateway prefix, a store, bus, inbox and tasks, probes, OpenAPI and generated reference
pages, a CLI and logging. The Specification index lists every area.

## Read first

- **[The wiki](https://github.com/kubed-io/quick-mcp/wiki)** is the manual, checked out as a
  submodule at `docs/`. `docs/` is the wiki's own repository: [CONTRIBUTING.md](CONTRIBUTING.md)
  says which branch to commit on, and you never push the wiki's `master`.
- **[The spec](https://github.com/kubed-io/quick-mcp/wiki/Specification)** is what the package
  promises, as numbered requirements, at `docs/superpowers/specs/`. A behaviour change edits it in the
  same change.
- **[CONTRIBUTING.md](CONTRIBUTING.md)** is the loop: setup, what CI runs, how the changelog is
  written.
- **[README.md](README.md)** advertises. It links out and explains nothing.

This repo ships **a Python distribution and nothing else**: no image, no Kubernetes manifests.

## Layout

| Path | What it is |
| --- | --- |
| `kubed/mcp/` | the package; `kubed/` is a namespace and `mcp/` is the library |
| `tests/` | pytest, no network but the Redis `STORE_TEST_REDIS_URL` names, skipped when it is unset |
| `docs/` | the wiki, as a submodule |
| `.github/` | workflows, dependabot, zizmor, and the review instructions |

## Downstream projects

These kubed-io servers build on this package. The agent flow reads them from
[`.github/downstream.json`](.github/downstream.json):

| Repo | What it uses |
| --- | --- |
| [kubed-io/selenium-flow](https://github.com/kubed-io/selenium-flow) | the server base, `protocol`, `request`, `skills`, `plugins` and `auth` |
| [kubed-io/mcp-kb](https://github.com/kubed-io/mcp-kb) | the server base, `protocol`, `skills` and `request` |
| [kubed-io/hotline](https://github.com/kubed-io/hotline) | the server base, the store, bus, inbox and tasks, telemetry, OpenAPI, the CLI and the built-in probes |

A change to a public name reaches every one of them. An epic's release candidates reach them through
the agent flow: the first rc opens an "Upgrade `kubed-mcp`" issue in each, linked to the epic, whose agent
works against the rc and talks to the epic's. The final release tells each of those pull requests
to move its pin. A merge to main releases at its pull request's `release:patch`, `release:minor`
or `release:major` label (`publish.yml`); a pull request without one releases nothing.

## Things that cost someone an afternoon

- **`kubed/` is a PEP 420 namespace and has no `__init__.py`.** That is what lets `kubed.mcp` install
  beside `kubed.mcp_kb` and `kubed.selenium_flow`. Adding one breaks the pair silently, in whichever
  environment resolves second.
- **An entry-point group is an interface.** A member is a class implementing it, found by name. Never
  change a group's contract without versioning it, because the implementations live in other
  packages.
- **A glob ending in `**` is written `dir/**/*`.** Before Python 3.13 a trailing `**` matches
  directories only, so the pattern serves nothing on the oldest interpreter and everything on the
  newest, with no error either way.

## House rules that apply here

- **The maintainer is Dr K.** This repository is public: no first name, surname, personal email or
  homelab hostname in a file, a commit message or a PR. `CODEOWNERS` is the one place a handle lives.
- **A feature belongs in kubed-mcp only when at least two of its callers (hotline, selenium-flow,
  mcp-kb) use it.** Caller concepts (tenants, members, A2A) never appear in kubed-mcp's code, specs
  or tests; use neutral examples.
- **The changelog is the release notes, not a work log.** `publish.yml` hands `[Unreleased]` to
  `duplocloud/version-bump`, which puts it straight into the GitHub Release. One short line per
  entry, saying what someone can now do. Internal work earns no line and takes the `no changelog`
  label. Only ever edit `[Unreleased]`, and never write a version heading: versions come from git
  tags. Full rules in [CONTRIBUTING.md](CONTRIBUTING.md#the-changelog).
- **A public name is a contract.** Servers import this package, so renaming, retyping or removing one
  is a breaking change. Adding an optional argument is safe.
- **No backwards compatibility for its own sake.** Every consumer is ours: change them all,
  and purge the old shape rather than carry it.
- `.github/zizmor.yml` records *why* each relaxed rule is relaxed. An ignore without a reason does
  not belong there.
- No `Makefile`. Everything is `pyproject.toml` plus scripts.
- Verify an action's current latest major with `gh api repos/<owner>/<repo>/releases/latest` before
  any `uses:`, and use the `ubuntu-26.04` runner, never `ubuntu-latest`.
