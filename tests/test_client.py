"""The resolved Client and its cascade (CLT-2 to CLT-9), on ``_Clients`` with no server."""

import dataclasses
from types import SimpleNamespace

import pytest

from kubed.mcp.client import Client, _Clients

pytestmark = pytest.mark.unit


def info(name, version="1"):
    return SimpleNamespace(name=name, version=version)


def values(*, query=None, **headers):
    return (
        {k: [v] for k, v in (query or {}).items()},
        {k.replace("_", "-"): [v] for k, v in headers.items()},
    )


def test_client_with_nothing_has_no_name():
    c = Client()
    assert (c.name, c.raw_name, c.version, c.user_agent) == (None, None, None, None)
    assert c.source == "none"
    assert hash(c) == hash(Client()) and c == Client()
    with pytest.raises(dataclasses.FrozenInstanceError):
        c.name = "x"


KNOWN = [
    ("claude-code", "claude"),
    ("antigravity-client", "antigravity"),
    ("codex-mcp-client", "codex"),
    ("gemini-cli-mcp-client", "gemini"),
    ("Visual Studio Code", "vscode"),
    ("Visual Studio Code - Insiders", "vscode"),
    ("cursor-vscode", "cursor"),
]


@pytest.mark.parametrize(("sent", "short"), KNOWN)
def test_the_known_names(sent, short):
    c = _Clients().resolve(None, info(sent, "3.4"), None)
    assert (c.name, c.raw_name, c.version, c.source) == (short, sent, "3.4", "request")
    c = _Clients().resolve(None, None, info(sent, "3.4"))
    assert (c.name, c.raw_name, c.version, c.source) == (short, sent, "3.4", "session")


@pytest.mark.parametrize("sent", ["visual studio code", "Claude-Code"])
def test_names_match_case_sensitively(sent):
    c = _Clients().resolve(None, info(sent), None)
    assert c.name is None and c.source == "none" and c.raw_name == sent


def test_the_user_agent_names_claude_and_codex():
    r = _Clients().resolve
    c = r(
        values(user_agent="claude-code/2.1.337 (claude-vscode, agent-sdk/0.3.337)"),
        None,
        None,
    )
    assert (c.name, c.source, c.version) == ("claude", "user_agent", "2.1.337")
    assert r(values(user_agent="codex-mcp-client/0.172.0"), None, None).name == "codex"
    assert r(values(user_agent="CLAUDE-CODE/1"), None, None).name == "claude"
    for ua in ("python-httpx/1", ""):
        assert r(values(user_agent=ua), None, None).name is None
    c = r(values(user_agent="Go-http-client/1.1"), None, None)
    assert c.user_agent == "Go-http-client/1.1"
    long = "claude-code/1 " + "x" * 300
    assert r(values(user_agent=long), None, None).user_agent == long[:256]


def test_the_weak_rows_guess_antigravity_and_gemini_from_the_user_agent():
    r = _Clients().resolve
    c = r(values(user_agent="Go-http-client/1.1"), None, None)
    assert (c.name, c.source, c.version) == ("antigravity", "user_agent", "1.1")
    assert r(values(user_agent="node"), None, None).name == "gemini"
    # only when nothing earlier named the client
    assert r(values(user_agent="node"), info("claude-code"), None).source == "request"
    # and they can be replaced
    clients = _Clients()
    clients.add("mine", user_agent=("node",))
    assert clients.resolve(values(user_agent="node"), None, None).name == "mine"


def test_the_cascade_order():
    r = _Clients().resolve
    v = values(x_mcp_client="acme", user_agent="codex-mcp-client/1")
    assert r(v, info("claude-code"), info("codex-mcp-client")).name == "acme"
    c = r(values(user_agent="x"), info("claude-code"), info("codex-mcp-client"))
    assert (c.name, c.source) == ("claude", "request")
    c = r(values(user_agent="codex-mcp-client/1"), None, info("claude-code"))
    assert (c.name, c.source) == ("claude", "session")


def test_an_unknown_clientinfo_does_not_stop_the_walk():
    c = _Clients().resolve(
        values(user_agent="claude-code/2"), info("my-sdk", "9"), None
    )
    assert (c.name, c.source, c.raw_name, c.version) == (
        "claude",
        "user_agent",
        "my-sdk",
        "9",
    )


def test_a_gateways_name_is_skipped():
    r = _Clients().resolve
    c = r(None, info("agentgateway"), info("claude-code"))
    assert (c.name, c.source, c.raw_name) == ("claude", "session", "claude-code")
    assert r(None, info("AgentGateway/1.8"), None).raw_name is None
    c = r(values(user_agent="claude-code/2"), info("agentgateway"), None)
    assert (c.name, c.source, c.raw_name, c.version) == (
        "claude",
        "user_agent",
        None,
        "2",
    )


def test_the_explicit_input():
    r = _Clients("Kb").resolve
    v = values(query={"client": "q"}, x_mcp_client="x", kb_client="k")
    assert r(v, None, None).name == "k"
    assert r(values(query={"client": "q"}, x_mcp_client="x"), None, None).name == "x"
    c = r(values(query={"client": "q"}), None, None)
    assert (c.name, c.source) == ("q", "explicit")
    assert r(values(x_mcp_client=" Claude "), None, None).name == "claude"
    c = r(values(x_mcp_client="acme"), None, None)
    assert (c.name, c.source) == ("acme", "explicit")
    assert r(({}, {"x-mcp-client": ["a", "b"]}), None, None).name == "a"
    assert r(values(x_mcp_client=""), None, None).name is None
    # without a prefix the server's own header is not read
    assert _Clients().resolve(values(kb_client="k"), None, None).name is None


@pytest.mark.parametrize("bad", ["a b", "-x", "x" * 33, "é"])
def test_a_bad_explicit_value_falls_through_with_one_warning(bad):
    seen = []
    c = _Clients().resolve(
        values(x_mcp_client=bad, query={"client": "ok"}),
        None,
        None,
        warn=lambda source, value: seen.append((source, value)),
    )
    assert c.name == "ok"
    assert seen == [("header X-MCP-Client", bad[:64])]
    seen.clear()
    _Clients("Kb").resolve(
        values(kb_client=bad), None, None, warn=lambda s, v: seen.append((s, v))
    )
    assert seen == [("header Kb-Client", bad[:64])]
    seen.clear()
    _Clients().resolve(
        values(query={"client": bad}), None, None, warn=lambda s, v: seen.append((s, v))
    )
    assert seen == [("query parameter client", bad[:64])]
    assert (
        _Clients().resolve(values(x_mcp_client=bad), None, None, warn=None).name is None
    )


def test_a_long_bad_value_is_cut_in_the_warning():
    seen = []
    _Clients().resolve(
        values(x_mcp_client="é" * 100), None, None, warn=lambda s, v: seen.append(v)
    )
    assert seen == ["é" * 64]


def test_the_longest_prefix_wins_and_a_higher_layer_breaks_a_tie():
    c = _Clients()
    c.add("short", client_info=("Visual",))
    assert c.resolve(None, info("Visual Basic"), None).name == "short"
    assert c.resolve(None, info("Visual Studio Code"), None).name == "vscode"
    c.add("mine", client_info=("claude-code",))
    assert c.resolve(None, info("claude-code"), None).name == "mine"
    d = _Clients()
    d.add("code", client_info=("zed",))
    d.add("cfg", client_info=("zed",), layer="config")
    assert d.resolve(None, info("zed"), None).name == "code"
    d.add("cfg2", client_info=("claude-code",), layer="config")
    assert d.resolve(None, info("claude-code"), None).name == "cfg2"


def test_adding_rows():
    c = _Clients()
    c.add("claude", user_agent=("my-wrapper",))
    r = c.resolve
    assert r(values(user_agent="my-wrapper/1"), None, None).name == "claude"
    assert r(values(user_agent="claude-code/1"), None, None).name == "claude"
    assert r(None, info("my-proxy-1"), None).raw_name == "my-proxy-1"
    c.ignore("my-proxy")
    assert r(None, info("my-proxy-1"), None).raw_name is None


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.add("", client_info=("x",)),
        lambda c: c.add("a b", client_info=("x",)),
        lambda c: c.add("ok", client_info=("",)),
        lambda c: c.add("ok", user_agent=(3,)),
        lambda c: c.add("ok", client_info="abc"),
        lambda c: c.add("ok", user_agent="abc"),
        lambda c: c.ignore(""),
        lambda c: c.ignore("fine", ""),
    ],
)
def test_a_row_that_is_not_valid_is_refused_and_adds_nothing(call):
    c = _Clients()
    before = c.resolve(values(user_agent="ok/1"), info("ok"), None)
    with pytest.raises(ValueError):
        call(c)
    assert c.resolve(values(user_agent="ok/1"), info("ok"), None) == before
    assert c.resolve(None, info("fine"), None).raw_name == "fine"


@pytest.mark.parametrize("bad", [object(), info(None), info(3)])
def test_a_malformed_clientinfo_is_none(bad):
    for request, session in ((bad, None), (None, bad)):
        c = _Clients().resolve(None, request, session)
        assert c == Client()


def test_nothing_to_read():
    assert _Clients().resolve(None, None, None) == Client()
