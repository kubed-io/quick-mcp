"""The member paths no archive may hold, whichever file they came from (BND-7)."""

from __future__ import annotations

import logging

import pytest
from bundle_server import kit_server
from fastmcp.utilities.tests import asgi_server
from plugin_server import agent_md, command_md, skill

from kubed.mcp._bundles.contents import ArchiveFailed
from kubed.mcp._bundles.zipped import zipped


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/agents/a.md",
        "agents//a.md",
        "agents/",
        "./agents/a.md",
        "agents/./a.md",
        "../a.md",
        "agents/../../a.md",
        "agents/..",
        "agents/a\\..\\b.md",
        "C:evil.md",
        "agents/a\nb.md",
        "agents/a\x00.md",
        "agents/a\x7f.md",
        "agents/a\x85.md",
    ],
)
def test_an_unsafe_path_fails_the_zip(path):
    with pytest.raises(ArchiveFailed) as failed:
        zipped({"ok.md": b"", path: b""})
    # Quoted, so no control character reaches the log.
    assert str(failed.value).endswith(repr(path))


@pytest.mark.parametrize(
    "path", ["a.md", ".claude-plugin/plugin.json", "a/..b/c...md", "a/my file é.md"]
)
def test_an_odd_but_safe_path_is_kept(path):
    assert zipped({path: b"x"})


@pytest.mark.parametrize(
    "files",
    [
        {"commands/a\\..\\..\\b.md": command_md()},
        {"agents/a\\..\\..\\b.md": agent_md("ok")},
        {"agents/C:evil.md": agent_md("ok")},
        {"agents/new\nl.md": agent_md("ok")},
        {"skills/s/SKILL.md": skill("s"), "skills/s/new\nline.md": "q"},
    ],
    ids=["command", "agent", "colon", "newline", "skill-file"],
)
async def test_an_unsafe_file_name_fails_the_archive(tmp_path, caplog, files):
    mcp = kit_server(tmp_path, files)

    async with asgi_server(mcp.server) as running, running.http_client() as http:
        answers = [await http.get("/plugins/kit/kit.zip") for _ in range(2)]

    for r in answers:
        assert r.status_code == 500
        assert r.json() == {"error": "internal", "detail": None}
    [logged] = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert "archive kit/kit.zip failed" in logged
    assert repr(list(files)[-1]) in logged
