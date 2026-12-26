# Contributing

## Run the tests

You need Python 3.11 or later and git. Clone the repository with its wiki, make a virtual
environment, and install the package with its test and tasks extras:

```sh
git clone --recurse-submodules https://github.com/kubed-io/quick-mcp.git
cd quick-mcp
python3 -m venv .venv
.venv/bin/pip install -e ".[test,tasks]"
.venv/bin/pytest -n 4 --dist loadfile
```

That runs the whole suite on four workers in a little over a minute without Redis, against three
minutes in one process. Each test file stays on one worker. The order is shuffled on every run, and
the seed is printed at the top: `--randomly-seed=<seed>` repeats that order, and `-p no:randomly`
keeps the files' own. A single file or test runs in one process: leave out `-n 4 --dist loadfile`.

A test that runs on both store engines, memory and [Redis][], skips its Redis leg unless
`STORE_TEST_REDIS_URL` names a Redis it can write to. To run those legs too, start one with
[Docker][] and point the variable at database 15:

```sh
docker run -d --name quick-mcp-redis -p 6379:6379 redis:8
STORE_TEST_REDIS_URL=redis://localhost:6379/15 .venv/bin/pytest -n 4 --dist loadfile
```

The tests use keys of their own and leave the rest of the database alone. Remove the container with
`docker rm -f quick-mcp-redis` when you are done. CI runs the same suite with a Redis beside it,
from [`.github/workflows/test.yml`][test-workflow].

Lint and format with [ruff][], which the `test` extra installs. CI checks both:

```sh
.venv/bin/ruff check .
.venv/bin/ruff format .
```

## Where things live

| Path | Holds |
|---|---|
| [`kubed/mcp/`][library] | the library |
| [`tests/`][tests] | [pytest][], with no network but the Redis `STORE_TEST_REDIS_URL` names |
| [`scripts/`][scripts] | helper scripts, such as `profile_cost.py` |
| [`.github/`][github-dir] | workflows, Dependabot, zizmor and the review instructions |
| `docs/` | the [wiki][] as a git submodule: the guides, and the spec and plans under `superpowers/` |

`kubed/` is a [PEP 420][] namespace package and has no `__init__.py`. That is what lets `kubed.mcp`
install beside `kubed.mcp_kb` and `kubed.selenium_flow`.

## The spec and the wiki

What the library does is [the spec][spec], `docs/superpowers/specs/` in the submodule: one file per
area with numbered requirements, each true of the code or marked *(proposed)*. When behaviour
changes, the spec changes in the same pull request. Designs and plans are dated files in
`docs/superpowers/plans/`, each with a History header.

`docs/` is the wiki's own git repository. The build doesn't need it, so a clone without it works;
an existing clone gets it with `git submodule update --init`. To change a page, commit inside
`docs/` on a wiki branch named after your branch, push it, then commit the `docs` pointer here.
Never push the wiki's `master`: the [wiki workflow][wiki-workflow] publishes it after a merge.

## Pull requests

Work on a branch and open a pull request against `main`. The pull request is assigned to its
author, and every change needs the owner's review. A draft runs no checks.

Every commit is signed. A pull request with an unverified commit does not merge.

Before changing a public name or an entry-point group, read [AGENTS.md][agents]: it carries the
rules that are easy to break by accident.

## Changing a public name

Servers import this package, so renaming, retyping or removing a public name is a breaking change.
Its consumers are all ours, the repositories [`.github/downstream.json`][downstream] lists. The
change ships with a `BREAKING:` changelog line and the matching change in each of them, and the old
shape is removed rather than carried. Adding an optional argument is safe.

## The changelog

A pull request needs a new entry under `[Unreleased]` in [CHANGELOG.md][changelog], or the
`no changelog` label. The [publish workflow][publish-workflow] hands that section to
`duplocloud/version-bump`, which stamps a version heading on it and puts it in the GitHub Release
as it is. So the changelog is the release notes, written for a stranger:

- One short line per entry, saying what someone can now do. No reasoning, and nothing about what
  it replaced.
- Lead with the capability. Bold the lead only on an entry someone would choose the release for.
- Internal work, such as CI, refactors, dependency bumps, tests and docs, usually earns no line.
  Its pull request takes the `no changelog` label instead.
- Use only `Added`, `Changed`, `Fixed` and `Removed`, in that order, and only the ones you have.
  Only a `BREAKING:` entry may run long.

Edit only `[Unreleased]`: every section below it carries a version and is never changed. Never add
a version heading or bump a version. Versions come from git tags, and the release flow owns them.

[agents]: https://github.com/kubed-io/quick-mcp/blob/main/AGENTS.md
[changelog]: https://github.com/kubed-io/quick-mcp/blob/main/CHANGELOG.md
[Docker]: https://www.docker.com/
[downstream]: https://github.com/kubed-io/quick-mcp/blob/main/.github/downstream.json
[github-dir]: https://github.com/kubed-io/quick-mcp/tree/main/.github
[library]: https://github.com/kubed-io/quick-mcp/tree/main/kubed/mcp
[PEP 420]: https://peps.python.org/pep-0420/
[publish-workflow]: https://github.com/kubed-io/quick-mcp/blob/main/.github/workflows/publish.yml
[pytest]: https://docs.pytest.org/
[Redis]: https://redis.io/
[ruff]: https://docs.astral.sh/ruff/
[scripts]: https://github.com/kubed-io/quick-mcp/tree/main/scripts
[spec]: https://github.com/kubed-io/quick-mcp/wiki/Specification
[test-workflow]: https://github.com/kubed-io/quick-mcp/blob/main/.github/workflows/test.yml
[tests]: https://github.com/kubed-io/quick-mcp/tree/main/tests
[wiki]: https://github.com/kubed-io/quick-mcp/wiki
[wiki-workflow]: https://github.com/kubed-io/quick-mcp/blob/main/.github/workflows/wiki.yml
