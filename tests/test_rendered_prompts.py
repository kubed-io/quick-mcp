"""A prompt's address read rendered (PLUG-82, PLUG-83, GW-14, DLV-21):
``prompt://<namespace>/<path>?arguments=<JSON>`` renders as ``prompts/get`` does."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import pytest
from fastmcp import Client
from fastmcp.exceptions import ValidationError
from fastmcp.prompts import Message, Prompt, PromptArgument, PromptResult
from fastmcp.prompts.base import InputRequiredPromptResult
from gateway_server import kit, over_http
from mcp_types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    ElicitRequest,
    ElicitRequestFormParams,
    ImageContent,
    InputRequiredResult,
    ListRootsRequest,
)
from plugin_server import agent_md, served, write
from skill_server import request

from kubed.mcp import QuickMCP
from kubed.mcp.plugins import View
from kubed.mcp.prompts import read_command
from kubed.mcp.protocol import MCPError

pytestmark = pytest.mark.unit

GREET = "prompt://kit/greet.md"
TWO = "prompt://kit/two.md"
PLAIN = "prompt://kit/plain.md"
ONLY = "a prompt address takes only ?arguments="
NOT_STRINGS = "?arguments= is not a JSON object of strings"

FILES = {
    ".claude-plugin/plugin.json": json.dumps({"name": "p"}),
    "skills/guide/SKILL.md": "---\nname: guide\ndescription: A guide.\n---\n\n# Guide\n",
    "commands/greet.md": (
        "---\ndescription: Greet.\narguments:\n- name: who\n  required: true\n"
        "- name: tone\n  default: warmly\n---\nGreet {{ who }} {{ tone }}.\n"
    ),
    "commands/two.md": (
        "---\ndescription: Two.\narguments:\n- name: b\n  required: true\n"
        "- name: a\n  required: true\n---\n{{ a }} and {{ b }}.\n"
    ),
    "commands/plain.md": "---\ndescription: Plain.\n---\nNothing to fill.\n",
    "agents/scout.md": agent_md("scout"),
    "rules/style.md": "---\ndescription: Style.\n---\nTidy.\n",
}


def server(tmp_path, config: dict | None = None) -> QuickMCP:
    return served((write(tmp_path / "p", FILES), "kit"), config=config)


def at(uri: str, arguments: Any) -> str:
    """``uri`` with ``?arguments=`` and ``arguments`` as raw JSON."""
    return f"{uri}?arguments={json.dumps(arguments, separators=(',', ':'))}"


async def read(client, uri: str) -> dict:
    """``resources/read`` of ``uri``, sent as written."""
    return await request(client, "resources/read", uri=uri)


async def failed(client, uri: str) -> tuple[int, str, Any]:
    with pytest.raises(MCPError) as caught:
        await read(client, uri)
    error = caught.value.error
    return error.code, error.message, error.data


async def text_of(client, uri: str) -> str:
    (content,) = (await read(client, uri))["contents"]
    return content["text"]


# ---- rendering ---------------------------------------------------------------------


async def test_a_prompt_reads_rendered_as_prompts_get_renders(tmp_path):
    uri = at(GREET, {"who": "x"})
    async with Client(server(tmp_path).server) as client:
        result = await read(client, uri)
        got = await client.get_prompt("kit_greet", {"who": "x"})
    (content,) = result["contents"]
    assert content["uri"] == uri
    assert content["mimeType"] == "text/markdown"
    assert content["text"] == got.messages[0].content.text == "Greet x warmly.\n"


@pytest.mark.parametrize(
    "query",
    [
        '{"who":"a b"}',
        "%7B%22who%22%3A%22a%20b%22%7D",
        "{%22who%22:%20%22a%20b%22}",
    ],
    ids=["raw", "encoded", "partly"],
)
async def test_a_raw_and_an_encoded_value_read_alike(tmp_path, query):
    async with Client(server(tmp_path).server) as client:
        assert await text_of(client, f"{GREET}?arguments={query}") == (
            "Greet a b warmly.\n"
        )


async def test_fastmcps_own_client_reads_it(tmp_path):
    async with Client(server(tmp_path).server) as client:
        (content,) = await client.read_resource(at(GREET, {"who": "a/b c"}))
    assert content.text == "Greet a/b c warmly.\n"


async def test_a_plus_stays_a_plus(tmp_path):
    async with Client(server(tmp_path).server) as client:
        assert await text_of(client, at(GREET, {"who": "a+b"})) == (
            "Greet a+b warmly.\n"
        )


async def test_an_empty_object_renders_with_no_argument(tmp_path):
    async with Client(server(tmp_path).server) as client:
        assert await text_of(client, f"{PLAIN}?arguments={{}}") == "Nothing to fill.\n"


@pytest.mark.parametrize("blank", [None, ""], ids=["null", "empty"])
async def test_null_and_empty_are_not_given(tmp_path, blank):
    async with Client(server(tmp_path).server) as client:
        text = await text_of(client, at(GREET, {"who": "x", "tone": blank}))
    assert text == "Greet x warmly.\n"


async def test_the_first_of_a_repeated_arguments_is_read(tmp_path):
    uri = f'{GREET}?arguments={{"who":"x"}}&arguments={{"who":"y"}}'
    async with Client(server(tmp_path).server) as client:
        assert await text_of(client, uri) == "Greet x warmly.\n"


async def test_a_plain_read_stays_the_file(tmp_path):
    async with Client(server(tmp_path).server) as client:
        assert await text_of(client, GREET) == FILES["commands/greet.md"]


async def test_the_rendered_read_is_never_listed(tmp_path):
    config = {"delivery": {"listed": "skills,prompts,agents,rules"}}
    async with Client(server(tmp_path, config).server) as client:
        listed = [str(r.uri) for r in await client.list_resources()]
        templates = await client.list_resource_templates()
    assert GREET in listed
    assert not [uri for uri in listed if "?" in uri]
    assert templates == []


# ---- refusals ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("arguments", "missing"),
    [({}, "b, a"), ({"a": "1"}, "b"), ({"a": None, "b": ""}, "b, a")],
)
async def test_a_missing_required_argument_fails_in_declared_order(
    tmp_path, arguments, missing
):
    uri = at(TWO, arguments)
    async with Client(server(tmp_path).server) as client:
        code, message, data = await failed(client, uri)
    assert (code, message, data) == (
        INVALID_PARAMS,
        f"Cannot render {uri!r}: missing {missing}",
        {"uri": uri},
    )


@pytest.mark.parametrize(
    "value",
    ["", "nope", "[1]", '"x"', '{"who":1}', '{"who":["x"]}', "%7B", '{"who":true}'],
)
async def test_a_value_that_is_no_object_of_strings_fails(tmp_path, value):
    uri = f"{GREET}?arguments={value}"
    async with Client(server(tmp_path).server) as client:
        code, message, data = await failed(client, uri)
    assert (code, data) == (INVALID_PARAMS, {"uri": uri})
    assert message == f"Cannot render {uri!r}: {NOT_STRINGS}"


async def test_a_value_nested_past_the_decoders_depth_fails_the_same(tmp_path):
    # The C decoder raises RecursionError, not ValueError, past its depth.
    deep = 100_000
    uri = f"{GREET}?arguments=" + '{"who":' + "[" * deep + "]" * deep + "}"
    async with Client(server(tmp_path).server) as client:
        code, message, data = await failed(client, uri)
    assert (code, data) == (INVALID_PARAMS, {"uri": uri})
    assert message == f"Cannot render {uri!r}: {NOT_STRINGS}"


@pytest.mark.parametrize(
    "query",
    ["?", "?x=1", "?arguments={}&x=1", "?wait=1s", "?arguments", "?Arguments={}"],
)
async def test_any_other_query_on_a_prompt_is_a_miss_that_says_so(tmp_path, query):
    uri = f"{PLAIN}{query}"
    async with Client(server(tmp_path).server) as client:
        code, message, data = await failed(client, uri)
    assert (code, message, data) == (
        INVALID_PARAMS,
        f"Resource not found: {uri!r}: {ONLY}",
        {"uri": uri},
    )


@pytest.mark.parametrize(
    "uri",
    [
        "agent://kit/scout.md",
        "rule://kit/style.md",
        "prompt://kit",
        "prompt://kit/_index.md",
        "prompt://kit/_index.json",
        "skill://kit/guide/SKILL.md",
        "prompt://kit/missing.md",
    ],
)
async def test_any_other_address_with_the_query_is_the_plain_miss(tmp_path, uri):
    sent = f"{uri}?arguments={{}}"
    async with Client(server(tmp_path).server) as client:
        code, message, data = await failed(client, sent)
    assert (code, message, data) == (
        INVALID_PARAMS,
        f"Resource not found: {sent!r}",
        {"uri": sent},
    )


async def test_an_unadmitted_prompt_is_the_plain_miss(tmp_path):
    mcp = server(tmp_path)
    mcp.plugin_view(lambda: View("none", lambda plugin: False))
    uri = at(GREET, {"who": "x"})
    async with Client(mcp.server) as client:
        assert await failed(client, uri) == (
            INVALID_PARAMS,
            f"Resource not found: {uri!r}",
            {"uri": uri},
        )


# ---- a reader's prompt, rendered in its own dialect (PLUG-62) ----------------------


class Dialect(Prompt):
    """A reader's prompt: ``$ARGUMENTS`` filled in, or what its name asks for."""

    async def render(self, arguments: dict | None = None) -> Any:
        arguments = arguments or {}
        kind = self.name.removeprefix("kit_")
        if kind == "dialect":
            return "Do $ARGUMENTS now.".replace("$ARGUMENTS", arguments.get("q", ""))
        if kind == "multi":
            return [Message("One."), Message("Two.")]
        if kind == "assistant":
            return [Message("One."), Message("Two.", role="assistant")]
        if kind == "image":
            image = ImageContent(type="image", data="AA==", mimeType="image/png")
            return PromptResult([Message(image)])
        if kind == "check":
            raise ValidationError("q must be one word")
        if kind == "boom":
            raise RuntimeError("a secret")
        if kind == "bare":
            roots = {"roots": ListRootsRequest()}
            return InputRequiredPromptResult(InputRequiredResult(input_requests=roots))
        assert kind == "ask"
        form = ElicitRequestFormParams(
            message="Need q.",
            requested_schema={
                "type": "object",
                "properties": {"detail": {"type": "string"}},
                "required": ["detail"],
            },
        )
        return InputRequiredPromptResult(
            InputRequiredResult(input_requests={"q": ElicitRequest(params=form)})
        )


KINDS = ("dialect", "multi", "assistant", "image", "check", "boom", "ask", "bare")


def dialects(tmp_path) -> QuickMCP:
    mcp = QuickMCP("t")

    @mcp.command_reader
    def reader(text, path, name, plugin):
        if name == "kit_greet":
            return read_command(text, path, name, plugin)
        q = PromptArgument(name="q", required=False)
        return Dialect(name=name, description="D.", arguments=[q])

    files = {f"commands/{kind}.md": "Body.\n" for kind in KINDS}
    files["commands/greet.md"] = FILES["commands/greet.md"]
    mcp.add_plugin(write(tmp_path / "d", files), namespace="kit")
    return mcp


async def test_a_readers_prompt_renders_in_its_own_dialect(tmp_path):
    async with Client(dialects(tmp_path).server) as client:
        assert await text_of(client, at("prompt://kit/dialect.md", {"q": "it"})) == (
            "Do it now."
        )
        assert await text_of(client, "prompt://kit/multi.md?arguments={}") == (
            "One.\n\nTwo."
        )


@pytest.mark.parametrize("kind", ["assistant", "image"])
async def test_more_than_user_text_does_not_flatten(tmp_path, kind):
    uri = f"prompt://kit/{kind}.md?arguments={{}}"
    async with Client(dialects(tmp_path).server) as client:
        assert await failed(client, uri) == (
            INVALID_PARAMS,
            f"Cannot render {uri!r}: it renders more than user text: get it with "
            "prompts/get",
            {"uri": uri},
        )


async def test_a_readers_own_check_is_named(tmp_path):
    uri = at("prompt://kit/check.md", {"q": "two words"})
    async with Client(dialects(tmp_path).server) as client:
        assert await failed(client, uri) == (
            INVALID_PARAMS,
            f"Cannot render {uri!r}: q must be one word",
            {"uri": uri},
        )


async def test_a_prompt_that_breaks_is_an_internal_error(tmp_path):
    uri = "prompt://kit/boom.md?arguments={}"
    async with Client(dialects(tmp_path).server) as client:
        code, message, _ = await failed(client, uri)
    assert (code, message) == (INTERNAL_ERROR, "Internal server error")


async def test_a_render_that_asks_for_input_fails_as_missing(tmp_path):
    uri = "prompt://kit/ask.md?arguments={}"
    async with Client(dialects(tmp_path).server) as client:
        assert await failed(client, uri) == (
            INVALID_PARAMS,
            f"Cannot render {uri!r}: missing detail",
            {"uri": uri},
        )


# ---- behind a gateway prefix, and through read_resource ----------------------------

ASK = "prompt://lib/ask.md"


async def test_behind_a_prefix_it_renders_and_is_prefixed(tmp_path):
    # GW-14: a %2F in the query is kept; GW-7: the text is prefixed after the arguments.
    value = quote(json.dumps({"topic": "a/b"}), safe="")
    assert "%2F" in value
    sent = f"kb+{ASK}?arguments={value}"
    async with over_http(kit(tmp_path), header="kb+") as client:
        (content,) = (await read(client, sent))["contents"]
        plain = await text_of(client, f"{ASK}?arguments={value}")
    assert content["uri"] == sent
    assert content["text"] == (
        "Ask about a/b; see skill://kb/lib/guide/SKILL.md and kb+prompt://lib/ask.md.\n"
    )
    assert plain == content["text"]


async def test_behind_a_prefix_a_refusal_names_the_address_sent(tmp_path):
    sent = f"kb+{ASK}?arguments={{}}"
    async with over_http(kit(tmp_path), header="kb+") as client:
        assert await failed(client, sent) == (
            INVALID_PARAMS,
            f"Cannot render {sent!r}: missing topic",
            {"uri": sent},
        )


@pytest.mark.parametrize(
    "uri",
    ["kb+prompt://lib/a%2Fb.md?arguments={}", "kb+prompt://lib%2fask.md"],
)
async def test_a_2f_in_the_path_still_resolves_to_nothing(tmp_path, uri):
    async with over_http(kit(tmp_path), header="kb+") as client:
        code, message, _ = await failed(client, uri)
    assert (code, message) == (INVALID_PARAMS, f"Resource not found: {uri!r}")


async def test_read_resource_renders_it_and_fails_as_a_tool(tmp_path):  # DLV-21
    off = {"X-MCP-Resources": "off"}
    async with over_http(server(tmp_path), headers=off) as client:
        good = await client.call_tool(
            "read_resource", {"uri": at(GREET, {"who": "x"})}, raise_on_error=False
        )
        bad = await client.call_tool(
            "read_resource", {"uri": f"{TWO}?arguments={{}}"}, raise_on_error=False
        )
    assert not good.is_error
    assert [c.text for c in good.content] == ["Greet x warmly.\n"]
    assert bad.is_error
    assert bad.content[0].text == (
        f"Cannot render '{TWO}?arguments={{}}': missing b, a"
    )


@pytest.mark.parametrize(
    "uri",
    [
        "kb+skill://lib/guide/SKILL.md?x=%2F..%2F",
        "skill://kb/lib/guide/SKILL.md?x=a%2Fb",
        "kb+agent://lib/scout.md?arguments=%7B%22a%22%3A%22%2F%22%7D",
    ],
)
async def test_a_2f_in_any_other_query_is_still_a_miss(tmp_path, uri):
    # GW-14 lets the query through; nothing else answers a query.
    async with over_http(kit(tmp_path), header="kb+") as client:
        code, message, _ = await failed(client, uri)
    assert (code, message) == (INVALID_PARAMS, f"Resource not found: {uri!r}")


async def test_the_render_goes_through_the_servers_middleware(tmp_path):
    from fastmcp.server.middleware import Middleware

    seen: list[str] = []

    class Record(Middleware):
        async def on_get_prompt(self, context, call_next):
            seen.append(context.message.name)
            return await call_next(context)

    mcp = server(tmp_path)
    mcp.add_middleware(Record())
    async with Client(mcp.server) as client:
        await text_of(client, at(GREET, {"who": "x"}))
    assert seen == ["kit_greet"]


@pytest.mark.parametrize(
    ("arguments", "missing"), [({}, "q"), ({"q": "x"}, "input")], ids=["q", "none"]
)
async def test_an_ask_with_no_form_names_what_is_not_given(
    tmp_path, arguments, missing
):
    uri = at("prompt://kit/bare.md", arguments)
    async with Client(dialects(tmp_path).server) as client:
        assert await failed(client, uri) == (
            INVALID_PARAMS,
            f"Cannot render {uri!r}: missing {missing}",
            {"uri": uri},
        )
