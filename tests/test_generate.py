"""python -m kubed.mcp.generate: --write and --check on a server's generated/ folder, $schema."""

from __future__ import annotations

import json
import sys

import jsonschema
import pytest
import yaml
from openapi_spec_validator import validate

from kubed.mcp import QuickMCP, config_schema
from kubed.mcp import openapi as openapi_module
from kubed.mcp.generate import _settle, main

pytestmark = pytest.mark.unit

APP = "generate_app:mcp"
URL = "https://raw.githubusercontent.com/kubed-io/quick-mcp/HEAD/generated/config.schema.json"


@pytest.fixture
def named_repo(monkeypatch):
    """A distribution whose metadata names a GitHub repository, whatever is installed."""
    monkeypatch.setattr(
        openapi_module,
        "_about",
        lambda name: openapi_module._About(
            "1.2.3", "A server", "MIT", ("kubed-io", "quick-mcp") if name else None
        ),
    )


def test_write_then_check_is_clean(tmp_path):
    out = tmp_path / "generated"
    assert main([APP, "--write", "--out", str(out)]) == 0
    assert sorted(p.name for p in out.iterdir()) == [
        "config.schema.json",
        "openapi.yaml",
    ]
    doc = yaml.safe_load((out / "openapi.yaml").read_text())
    assert doc["info"]["version"] == "0.0.0"
    validate(doc)
    assert main([APP, "--check", "--out", str(out)]) == 0


def test_a_changed_or_missing_file_is_stale(tmp_path, capsys):
    out = tmp_path / "generated"
    main([APP, "--write", "--out", str(out)])
    (out / "openapi.yaml").write_text("openapi: 3.1.0\n")
    capsys.readouterr()
    assert main([APP, "--check", "--out", str(out)]) == 1
    seen = capsys.readouterr()
    assert "--- openapi.yaml (committed)" in seen.out
    assert "+++ openapi.yaml (generated)" in seen.out
    assert seen.err.strip() == (
        f"kubed.mcp.generate: openapi.yaml stale: regenerate with "
        f"python -m kubed.mcp.generate {APP} --write"
    )
    (out / "openapi.yaml").unlink()
    assert main([APP, "--check", "--out", str(out)]) == 1
    assert "openapi.yaml stale" in capsys.readouterr().err


def test_check_writes_nothing(tmp_path):
    out = tmp_path / "generated"
    assert main([APP, "--check", "--out", str(out)]) == 1
    assert not out.exists()


def test_a_file_written_by_hand_is_stale(tmp_path, capsys):
    out = tmp_path / "generated"
    main([APP, "--write", "--out", str(out)])
    (out / "notes.txt").write_text("hi")
    capsys.readouterr()
    assert main([APP, "--check", "--out", str(out)]) == 1
    assert "notes.txt stale" in capsys.readouterr().err


def test_settle_without_only_leaves_other_files_alone(tmp_path):
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "other.txt").write_text("x")
    kwargs = {"only": False, "prog": "p", "regenerate": "r"}
    assert _settle(tmp_path, {"a.txt": "a"}, write=False, **kwargs) == 0
    assert (
        _settle(tmp_path, {"a.txt": "a"}, write=False, **{**kwargs, "only": True}) == 1
    )


def test_an_unreadable_file_is_exit_2(tmp_path):
    out = tmp_path / "generated"
    (out / "openapi.yaml").mkdir(parents=True)
    assert main([APP, "--check", "--out", str(out)]) == 2


def test_write_replaces_a_corrupt_file(tmp_path):
    out = tmp_path / "generated"
    out.mkdir()
    (out / "config.schema.json").write_bytes(b"\xff\xfe")
    assert main([APP, "--write", "--out", str(out)]) == 0
    assert main([APP, "--check", "--out", str(out)]) == 0


def test_a_factory_is_called(tmp_path):
    out = tmp_path / "generated"
    assert main(["generate_app:make", "--write", "--out", str(out)]) == 0
    assert yaml.safe_load((out / "openapi.yaml").read_text())["info"]["title"] == "made"


@pytest.mark.parametrize("app", ["generate_app:NOT_A_SERVER", "nope:x", "nocolon"])
def test_an_app_that_is_not_a_server_is_exit_2(app, capsys, tmp_path):
    assert main([app, "--check", "--out", str(tmp_path)]) == 2
    err = capsys.readouterr().err
    assert err.strip() == (
        f"kubed.mcp.generate: {app} is not a QuickMCP or a callable returning one"
    )


def test_a_module_level_server_reads_none_of_the_commands_flags(tmp_path, monkeypatch):
    monkeypatch.delitem(sys.modules, "generate_app", raising=False)
    argv = sys.argv[:]
    assert main([APP, "--check", "--out", str(tmp_path)]) == 1  # loads; files missing
    assert sys.argv == argv


def test_config_names_the_file_the_server_loads(tmp_path, monkeypatch):
    monkeypatch.delenv("CONFIG_FILE", raising=False)
    first = tmp_path / "first"
    assert main(["generate_app:make", "--write", "--out", str(first)]) == 0
    assert (
        "/openapi.json" in yaml.safe_load((first / "openapi.yaml").read_text())["paths"]
    )
    conf = tmp_path / "c.yaml"
    conf.write_text(yaml.safe_dump({"server": {"openapi": False}}))
    out = tmp_path / "generated"
    assert (
        main(["generate_app:make", "--write", "--out", str(out), "--config", str(conf)])
        == 0
    )
    paths = yaml.safe_load((out / "openapi.yaml").read_text())["paths"]
    assert "/openapi.json" not in paths
    assert "/started" in paths
    import os

    assert "CONFIG_FILE" not in os.environ


def test_the_schema_id_is_the_raw_github_url(tmp_path, named_repo):
    out = tmp_path / "generated"
    assert main([APP, "--write", "--out", str(out)]) == 0
    written = json.loads((out / "config.schema.json").read_text())
    assert written["$id"] == URL
    from generate_app import mcp

    assert openapi_module.OpenAPI(mcp).config_schema()["$id"] == URL


async def test_the_served_schema_has_the_id_too(named_repo):
    from fastmcp.utilities.tests import asgi_server

    mcp = QuickMCP("t", environ={}, distribution="whatever")
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        served = (await http.get("/config.schema.json")).json()
    assert served["$id"] == URL


def test_a_relative_out_is_in_the_id(tmp_path, named_repo, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main([APP, "--write", "--out", "docs/api"]) == 0
    written = json.loads((tmp_path / "docs/api/config.schema.json").read_text())
    assert written["$id"] == URL.replace("/generated/", "/docs/api/")
    assert main([APP, "--check", "--out", "docs/api"]) == 0


def test_without_a_github_repository_there_is_no_id(tmp_path):
    out = tmp_path / "generated"
    main(["generate_app:make", "--write", "--out", str(out)])
    assert "$id" not in json.loads((out / "config.schema.json").read_text())


def test_a_file_with_its_schema_line_loads_and_validates(tmp_path):
    data = {"$schema": URL, "server": {"port": 9000}}
    (tmp_path / "c.yaml").write_text(yaml.safe_dump(data))
    mcp = QuickMCP("t", environ={"CONFIG_FILE": str(tmp_path / "c.yaml")})
    assert mcp.config.server.port == 9000
    jsonschema.validate(data, config_schema())


def test_the_root_declares_schema_first():
    props = config_schema()["properties"]
    assert next(iter(props)) == "$schema"
    assert props["$schema"]["type"] == "string"


def test_a_missing_dependency_in_the_app_reports_its_own_error(tmp_path, capsys):
    assert main(["generate_needs_missing:x", "--check", "--out", str(tmp_path)]) == 2
    err = capsys.readouterr().err
    assert "notamodule_zzz" in err and "not a QuickMCP" not in err


def test_an_attribute_error_in_the_module_reports_its_own_error(tmp_path, capsys):
    assert main(["generate_bad_attr:x", "--check", "--out", str(tmp_path)]) == 2
    err = capsys.readouterr().err
    assert "'object' object has no attribute 'nope'" in err
    assert "not a QuickMCP" not in err


def test_an_attribute_error_in_a_factory_reports_its_own_error(tmp_path, capsys):
    assert main(["generate_app:broken", "--check", "--out", str(tmp_path)]) == 2
    assert capsys.readouterr().err.strip() == "kubed.mcp.generate: factory trouble"


def test_files_are_written_with_lf(tmp_path):
    main([APP, "--write", "--out", str(tmp_path)])
    assert b"\r" not in (tmp_path / "openapi.yaml").read_bytes()
