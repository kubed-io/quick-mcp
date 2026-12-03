"""QuickMCP, its container and Inject[T], through a real FastMCP Client."""

from __future__ import annotations

import itertools
import json
import logging
import sys
from contextlib import asynccontextmanager

import pytest
from fastmcp import Client
from fastmcp.server.transforms import Namespace
from fastmcp.utilities.tests import asgi_server
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.testclient import TestClient
from starlette.websockets import WebSocket

import kubed.mcp.container
from kubed.mcp import Context, Inject, QuickMCP, ServingSettings, lookup

BUILT: dict[str, int] = {}
EVENTS: list[str] = []
WORKSPACE = {"name": "alpha"}
_ids = itertools.count(1)


@pytest.fixture(autouse=True)
def _clean() -> None:
    BUILT.clear()
    EVENTS.clear()
    WORKSPACE["name"] = "alpha"


def _count(name: str) -> int:
    BUILT[name] = BUILT.get(name, 0) + 1
    return next(_ids)


class Grid:
    def __init__(self) -> None:
        self.id = _count("Grid")
        self.url = "http://grid.example.com"


class Caller:
    def __init__(self, grid: Grid) -> None:
        self.id = _count("Caller")
        self.grid = grid


class Actions:
    """A transient built as a nested dependency of another transient."""

    def __init__(self, caller: Caller) -> None:
        self.caller = caller


class Workspace(str):
    """The session key: which workspace a call is about."""


def workspace() -> Workspace:
    return Workspace(WORKSPACE["name"])


class Origins:
    def __init__(self, name: Workspace, grid: Grid) -> None:
        self.id = _count("Origins")
        self.name = name
        self.grid = grid


def server(**options) -> QuickMCP:
    mcp = QuickMCP("test", **options)
    mcp.singleton(Grid)
    mcp.transient(Caller)
    mcp.transient(Actions)
    mcp.transient(Workspace, workspace)
    mcp.session(Origins, by=Workspace, ttl=60)

    @mcp.tool
    async def navigate(
        url: str,
        grid: Inject[Grid],
        caller: Inject[Caller],
        actions: Inject[Actions],
        ctx: Context,
    ) -> dict:
        """Open a URL."""
        return {
            "url": url,
            "grid": grid.id,
            "caller": caller.id,
            "nested_is_same": actions.caller is caller,
            "ctx": type(ctx).__name__,
        }

    @mcp.tool
    def origins(origins: Inject[Origins]) -> dict:
        """The calling workspace's origins."""
        return {"id": origins.id, "name": origins.name}

    return mcp


# -- Inject[T] -----------------------------------------------------------------


async def test_an_injected_parameter_is_not_in_the_schema() -> None:
    async with Client(server().server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    schema = tools["navigate"].input_schema
    assert sorted(schema["properties"]) == ["url"]
    assert schema["required"] == ["url"]
    assert tools["origins"].input_schema.get("properties", {}) == {}


async def test_a_client_sending_an_injected_name_is_refused() -> None:
    async with Client(server().server) as client:
        result = await client.call_tool(
            "navigate",
            {"url": "https://example.com", "grid": "x"},
            raise_on_error=False,
        )
    assert result.is_error
    assert "Unexpected keyword argument" in result.content[0].text
    assert "Grid" not in BUILT


async def test_a_direct_call_with_explicit_arguments_needs_no_container() -> None:
    mcp = QuickMCP("direct")

    @mcp.tool
    def where(url: str, grid: Inject[Grid]) -> str:
        return f"{url} via {grid.url}"

    fake = Grid.__new__(Grid)
    fake.url = "http://fake.example.com"
    assert where("https://example.com", fake) == (
        "https://example.com via http://fake.example.com"
    )
    assert "Grid" not in BUILT


async def test_inject_works_in_resource_templates_and_prompts() -> None:
    mcp = server()

    @mcp.resource("grid://{name}/status")
    def status(name: str, grid: Inject[Grid]) -> str:
        return f"{name}: {grid.url}"

    @mcp.prompt
    def ask(who: str, grid: Inject[Grid]) -> str:
        return f"{who}, use {grid.url}"

    async with Client(mcp.server) as client:
        templates = await client.list_resource_templates()
        read = await client.read_resource("grid://main/status")
        prompts = {prompt.name: prompt for prompt in await client.list_prompts()}
        prompt = await client.get_prompt("ask", {"who": "Dr K"})
    assert templates[0].uri_template == "grid://{name}/status"
    assert read[0].text == "main: http://grid.example.com"
    assert [argument.name for argument in prompts["ask"].arguments] == ["who"]
    assert prompt.messages[0].content.text == "Dr K, use http://grid.example.com"


def test_lookup_is_one_resolver_per_key() -> None:
    assert lookup(Grid) is lookup(Grid)
    assert lookup(Grid) is not lookup(Caller)


async def test_an_unregistered_key_is_refused_at_its_first_call() -> None:
    mcp = QuickMCP("bare")

    @mcp.tool
    async def needs(grid: Inject[Grid]) -> str:
        return grid.url

    @mcp.tool
    async def looks_up() -> str:
        return (await lookup(Grid)()).url

    async with Client(mcp.server) as client:
        injected = await client.call_tool("needs", {}, raise_on_error=False)
        looked = await client.call_tool("looks_up", {}, raise_on_error=False)
    assert injected.is_error
    assert looked.is_error
    assert "Grid is not registered" in looked.content[0].text


# -- lifetimes -------------------------------------------------------------------


async def test_a_singleton_is_built_once() -> None:
    async with Client(server().server) as client:
        first = (await client.call_tool("navigate", {"url": "a"})).data
        second = (await client.call_tool("navigate", {"url": "b"})).data
    assert first["grid"] == second["grid"]
    assert BUILT["Grid"] == 1


async def test_a_nested_factorys_return_type_is_never_read() -> None:
    mcp = QuickMCP("t", environ={})

    def register() -> None:
        import json as lazy  # a module only this function sees

        def build(grid: Grid) -> lazy.JSONDecoder:
            return lazy.JSONDecoder()

        mcp.singleton(json.JSONDecoder, build)

    mcp.singleton(Grid, Grid)
    register()

    @mcp.tool
    async def decode(d: Inject[json.JSONDecoder]) -> str:
        return type(d).__name__

    async with Client(mcp.server) as client:
        assert (await client.call_tool("decode", {})).data == "JSONDecoder"


async def test_a_string_parameter_annotation_still_resolves() -> None:
    mcp = QuickMCP("t", environ={})
    mcp.singleton(Grid, Grid)

    def build(
        grid: Grid,
    ) -> Caller:  # a string under `from __future__ import annotations`
        return Caller(grid)

    mcp.singleton(Caller, build)
    assert isinstance(await mcp._container.resolve(Caller), Caller)


async def test_a_class_factorys_string_annotations_use_its_init_globals() -> None:
    mcp = QuickMCP("t", environ={})
    mcp.singleton(Grid, Grid)
    mcp.singleton(Caller, Caller)
    caller = await mcp._container.resolve(Caller)
    assert caller.grid is await mcp._container.resolve(Grid)


class _CallableCaller:
    def __call__(self, grid: Grid) -> Caller:
        return Caller(grid)


class _NewOnlyCaller:
    def __new__(cls, grid: Grid) -> _NewOnlyCaller:
        self = super().__new__(cls)
        self.grid = grid
        return self


async def test_a_callable_instance_reads_its_classs_module() -> None:
    mcp = QuickMCP("t", environ={})
    mcp.singleton(Grid, Grid)
    mcp.singleton(Caller, _CallableCaller())
    assert isinstance(await mcp._container.resolve(Caller), Caller)


async def test_a_new_only_class_reads_its_new() -> None:
    mcp = QuickMCP("t", environ={})
    mcp.singleton(Grid, Grid)
    mcp.singleton(_NewOnlyCaller, _NewOnlyCaller)
    built = await mcp._container.resolve(_NewOnlyCaller)
    assert built.grid is await mcp._container.resolve(Grid)


async def test_a_partial_over_a_callable_instance_builds() -> None:
    import functools

    mcp = QuickMCP("t", environ={})
    mcp.singleton(Grid, Grid)
    mcp.singleton(Caller, functools.partial(_CallableCaller()))
    assert isinstance(await mcp._container.resolve(Caller), Caller)


def test_a_wrapper_loop_is_an_error_not_a_hang() -> None:
    import functools
    import threading

    def g() -> None: ...

    loop = functools.partial(g)
    g.__wrapped__ = loop  # type: ignore[attr-defined]
    raised: list[BaseException] = []

    def run() -> None:
        try:
            kubed.mcp.container._globals_of(loop)
        except BaseException as error:  # noqa: BLE001
            raised.append(error)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=2)
    assert not worker.is_alive(), "_globals_of never returned"
    assert len(raised) == 1
    assert isinstance(raised[0], ValueError)
    assert "wrapper loop when unwrapping" in str(raised[0])


async def test_a_class_reads_the_method_its_signature_does() -> None:
    namespace: dict[str, object] = {"Marker": Grid}  # no Grid here, no Caller
    exec(
        "class Base:\n    def __init__(self, grid: 'Marker'):\n        self.grid = grid\n",
        namespace,
    )
    base = namespace["Base"]

    class Sub(base):  # type: ignore[valid-type, misc]
        def __new__(cls, grid: Grid):
            return super().__new__(cls)

    mcp = QuickMCP("t", environ={})
    mcp.singleton(Grid, Grid)
    mcp.singleton(Sub, Sub)
    assert [p.annotation for p in kubed.mcp.container._parameters(Sub)] == [Grid]


async def test_a_parameter_annotation_that_names_nothing_is_a_name_error() -> None:
    mcp = QuickMCP("t", environ={})

    def build(x: Missing) -> None:  # noqa: F821
        return None

    mcp.singleton(Grid, build)
    with pytest.raises(NameError, match="Missing"):
        await mcp._container.resolve(Grid)


async def test_a_transient_is_built_once_per_call_and_shared_when_nested() -> None:
    async with Client(server().server) as client:
        first = (await client.call_tool("navigate", {"url": "a"})).data
        second = (await client.call_tool("navigate", {"url": "b"})).data
    assert first["caller"] != second["caller"]
    assert first["nested_is_same"] and second["nested_is_same"]
    assert BUILT["Caller"] == 2
    assert first["ctx"] == "Context"


async def test_a_session_is_built_once_per_value_of_its_key() -> None:
    async with Client(server().server) as client:
        first = (await client.call_tool("origins", {})).data
        again = (await client.call_tool("origins", {})).data
        WORKSPACE["name"] = "beta"
        other = (await client.call_tool("origins", {})).data
    assert first == again
    assert first["name"] == "alpha"
    assert other["name"] == "beta"
    assert other["id"] != first["id"]
    assert BUILT["Origins"] == 2


async def test_a_session_is_rebuilt_after_end_session() -> None:
    mcp = server()
    async with Client(mcp.server) as client:
        first = (await client.call_tool("origins", {})).data
        await mcp.end_session("alpha")
        second = (await client.call_tool("origins", {})).data
    assert second["id"] != first["id"]
    assert BUILT["Origins"] == 2


async def test_a_session_is_rebuilt_after_its_ttl(monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(kubed.mcp.container, "monotonic", lambda: now[0])
    async with Client(server().server) as client:
        first = (await client.call_tool("origins", {})).data
        now[0] += 59
        kept = (await client.call_tool("origins", {})).data
        now[0] += 61
        rebuilt = (await client.call_tool("origins", {})).data
    assert kept == first
    assert rebuilt["id"] != first["id"]
    assert BUILT["Origins"] == 2


# -- the order rule ------------------------------------------------------------


class Pinned:
    """A singleton that asks for a transient: refused."""

    def __init__(self, caller: Caller) -> None:
        self.caller = caller


class Sticky:
    """A session that asks for a transient other than its own key: refused."""

    def __init__(self, caller: Caller) -> None:
        self.caller = caller


async def test_a_longer_lifetime_never_depends_on_a_shorter_one() -> None:
    mcp = server()
    mcp.singleton(Pinned)
    mcp.session(Sticky, by=Workspace, ttl=60)

    @mcp.tool
    async def pinned() -> str:
        return type(await lookup(Pinned)()).__name__

    @mcp.tool
    async def sticky() -> str:
        return type(await lookup(Sticky)()).__name__

    @mcp.tool
    def injected(pinned: Inject[Pinned]) -> str:
        return "never"

    async with Client(mcp.server) as client:
        singleton = await client.call_tool("pinned", {}, raise_on_error=False)
        session = await client.call_tool("sticky", {}, raise_on_error=False)
        through_inject = await client.call_tool("injected", {}, raise_on_error=False)
        allowed = (await client.call_tool("origins", {})).data
    assert singleton.is_error and session.is_error and through_inject.is_error
    assert "Pinned is a singleton and cannot depend on Caller, a transient" in (
        singleton.content[0].text
    )
    assert "Sticky is a session and cannot depend on Caller, a transient" in (
        session.content[0].text
    )
    # A session may take its own key, which never changes for the session's life.
    assert allowed["name"] == "alpha"


# -- async factories and teardown ---------------------------------------------


class Bus:
    pass


class Monitor:
    def __init__(self, bus: Bus) -> None:
        self.bus = bus


class Scrubber:
    pass


class Page:
    pass


async def make_bus() -> Bus:
    EVENTS.append("bus built")
    return Bus()


@asynccontextmanager
async def make_monitor(bus: Bus):
    EVENTS.append("monitor started")
    yield Monitor(bus)
    EVENTS.append("monitor stopped")


@asynccontextmanager
async def make_scrubber(name: Workspace):
    EVENTS.append(f"scrubber {name} started")
    yield Scrubber()
    EVENTS.append(f"scrubber {name} stopped")


@asynccontextmanager
async def make_page(monitor: Monitor):
    EVENTS.append("page opened")
    yield Page()
    EVENTS.append("page closed")


async def test_async_factories_and_context_managers_tear_down_in_reverse() -> None:
    mcp = server()
    mcp.singleton(Bus, make_bus)
    mcp.singleton(Monitor, make_monitor)
    mcp.session(Scrubber, make_scrubber, by=Workspace, ttl=60)
    mcp.transient(Page, make_page)

    @mcp.tool
    async def watch(
        monitor: Inject[Monitor], scrubber: Inject[Scrubber], page: Inject[Page]
    ) -> bool:
        EVENTS.append("tool ran")
        return isinstance(monitor.bus, Bus)

    async with Client(mcp.server) as client:
        assert (await client.call_tool("watch", {})).data is True
        EVENTS.append("call ended")
        await mcp.end_session("alpha")
        EVENTS.append("session ended")
        WORKSPACE["name"] = "beta"
        await client.call_tool("watch", {})
        EVENTS.append("client closing")
    assert EVENTS == [
        "bus built",
        "monitor started",
        "scrubber alpha started",
        "page opened",
        "tool ran",
        "page closed",  # a transient ends with its call
        "call ended",
        "scrubber alpha stopped",  # a session ends when it is ended
        "session ended",
        "scrubber beta started",
        "page opened",
        "tool ran",
        "page closed",
        "client closing",
        "scrubber beta stopped",  # at shutdown: open sessions, then singletons
        "monitor stopped",
    ]


async def test_a_lifespan_passed_in_runs_inside_the_containers() -> None:
    @asynccontextmanager
    async def lifespan(server):
        EVENTS.append("lifespan up")
        yield {"answer": 42}
        EVENTS.append("lifespan down")

    mcp = server(lifespan=lifespan)
    mcp.singleton(Monitor, make_monitor)
    mcp.singleton(Bus, make_bus)

    @mcp.tool
    async def answer(ctx: Context, monitor: Inject[Monitor]) -> int:
        return ctx.lifespan_context["answer"]

    async with Client(mcp.server) as client:
        assert (await client.call_tool("answer", {})).data == 42
    assert EVENTS[0] == "lifespan up"
    assert EVENTS[-2:] == ["lifespan down", "monitor stopped"]


async def test_singletons_are_built_again_after_a_restart() -> None:
    mcp = server()
    for _ in range(2):
        async with Client(mcp.server) as client:
            await client.call_tool("navigate", {"url": "a"})
    assert BUILT["Grid"] == 2


class Booted:
    """Built before the server starts, by the caller, who owns its lifetime."""

    def __init__(self) -> None:
        self.id = _count("Booted")

    async def __aenter__(self) -> Booted:
        EVENTS.append("booted entered")
        return self

    async def __aexit__(self, *exc) -> None:
        EVENTS.append("booted exited")


class Reader:
    def __init__(self, booted: Booted) -> None:
        self.booted = booted


async def test_a_singleton_instance_is_injected_and_never_built_or_torn_down() -> None:
    booted = Booted()
    mcp = QuickMCP("instance")
    mcp.singleton(Booted, instance=booted)
    mcp.transient(Reader)

    @mcp.tool
    def ids(booted: Inject[Booted], reader: Inject[Reader]) -> list[int]:
        return [booted.id, reader.booted.id]

    for _ in range(2):  # a restart keeps it: it was never the container's
        async with Client(mcp.server) as client:
            assert (await client.call_tool("ids", {})).data == [booted.id] * 2
    assert BUILT["Booted"] == 1
    assert EVENTS == []


def test_a_singleton_takes_a_factory_or_an_instance_not_both() -> None:
    with pytest.raises(TypeError, match="a factory or an instance, not both"):
        QuickMCP("both").singleton(Grid, Grid, instance=Grid())


async def test_registering_a_key_again_replaces_its_instance_or_recipe() -> None:
    mcp = server()
    fake = Grid.__new__(Grid)
    fake.id = -1
    mcp.singleton(Grid, instance=fake)
    async with Client(mcp.server) as client:
        assert (await client.call_tool("navigate", {"url": "a"})).data["grid"] == -1
    mcp.singleton(Grid)
    async with Client(mcp.server) as client:
        assert (await client.call_tool("navigate", {"url": "a"})).data["grid"] > 0
    assert BUILT["Grid"] == 1


# -- override and config -------------------------------------------------------


async def test_override_replaces_what_a_key_resolves_to() -> None:
    mcp = server()
    fake = Grid.__new__(Grid)
    fake.id = -1
    mcp.override(Grid, fake)
    async with Client(mcp.server) as client:
        result = (await client.call_tool("navigate", {"url": "a"})).data
    assert result["grid"] == -1
    assert "Grid" not in BUILT


async def test_a_section_is_injectable_by_class() -> None:
    mcp = QuickMCP("configured", config={"serving": {"port": 9000}})

    @mcp.tool
    def port(settings: Inject[ServingSettings]) -> int:
        return settings.port

    async with Client(mcp.server) as client:
        assert (await client.call_tool("port", {})).data == 9000


async def test_a_factory_parameter_with_no_registered_type_needs_a_default() -> None:
    def grid(url, retries: int = 3) -> Grid:
        return Grid()

    mcp = QuickMCP("strict")
    mcp.singleton(Grid, grid)

    @mcp.tool
    async def where() -> str:
        return (await lookup(Grid)()).url

    async with Client(mcp.server) as client:
        result = await client.call_tool("where", {}, raise_on_error=False)
    assert result.is_error
    assert "needs 'url', which has no registered type and no default" in (
        result.content[0].text
    )


# -- FastMCP's own ---------------------------------------------------------------


async def test_a_transform_added_applies_to_every_tool() -> None:
    mcp = server()
    mcp.add_transform(Namespace("api"))
    async with Client(mcp.server) as client:
        names = {tool.name for tool in await client.list_tools()}
        result = (await client.call_tool("api_navigate", {"url": "a"})).data
    assert {"api_navigate", "api_origins"} <= names
    assert "navigate" not in names
    assert result["grid"] > 0


async def test_a_custom_route_answers_over_http() -> None:
    mcp = server()

    @mcp.custom_route("/ping", methods=["GET"], name="ping")
    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    assert health.__name__ == "health"  # the decorator hands back the handler
    async with asgi_server(mcp.server) as running, running.http_client() as http:
        answer = await http.get(str(running.app.url_path_for("ping")))
    assert answer.status_code == 200
    assert answer.json() == {"status": "ok"}


async def test_a_websocket_route_is_served_over_http() -> None:
    mcp = server()

    async def echo(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("echo " + await websocket.receive_text())
        await websocket.close()

    mcp.websocket_route("/live/{name}", echo, name="live")
    app = mcp.server.http_app()
    with TestClient(app) as client, client.websocket_connect("/live/a") as socket:
        socket.send_text("hi")
        assert socket.receive_text() == "echo hi"
    assert app.url_path_for("live", name="a") == "/live/a"


async def test_get_tool_is_the_tool_as_registered() -> None:
    mcp = server()
    tool = await mcp.get_tool("navigate")
    assert tool is not None
    assert set(tool.parameters["properties"]) == {"url"}  # no Inject, no Context
    assert await mcp.get_tool("nothing") is None


# -- run() ---------------------------------------------------------------------


def test_run_hands_fastmcps_logging_to_the_server(ran) -> None:
    fastmcp_logger = logging.getLogger("fastmcp")
    fastmcp_logger.addHandler(logging.NullHandler())
    fastmcp_logger.propagate = False
    QuickMCP("logged", config={"serving": {"transport": "http"}}).run()
    assert fastmcp_logger.handlers == []
    assert fastmcp_logger.propagate is True


def test_serving_over_http_leaves_fastmcps_logging_with_the_server(
    monkeypatch, root_logging, logs_kept
) -> None:
    """FastMCP's own run, not a stand-in: given a log level it would put its handlers
    back on its logger for the rest of the process. The config has one; run() never
    passes it."""
    seen: list[tuple[list[logging.Handler], bool]] = []

    async def serve(self, sockets=None) -> None:
        logger = logging.getLogger("fastmcp")
        seen.append((list(logger.handlers), logger.propagate))

    monkeypatch.setattr("uvicorn.Server.serve", serve)
    fastmcp_logger = logging.getLogger("fastmcp")
    QuickMCP(
        "served",
        config={
            "serving": {
                "transport": "http",
                "host": "127.0.0.1",
                "port": 0,
            },
            "logging": {"level": "DEBUG"},
        },
    ).run()
    assert seen == [([], True)]
    assert fastmcp_logger.handlers == []
    assert fastmcp_logger.propagate is True


# -- mcp.resolve ---------------------------------------------------------------


class Counter:
    """Something a route, a tool and a worker may all ask the server for."""


async def test_resolve_in_a_route_returns_the_singleton() -> None:
    mcp = QuickMCP("t", environ={})
    mcp.singleton(Counter)

    @mcp.custom_route("/counter", methods=["GET"], name="counter")
    async def counter(request: Request) -> JSONResponse:
        return JSONResponse({"id": id(await mcp.resolve(Counter))})

    @mcp.tool
    def which(counter: Inject[Counter]) -> int:
        """The singleton's id."""
        return id(counter)

    async with asgi_server(mcp.server) as running:
        async with running.http_client() as http:
            routed = (await http.get("/counter")).json()["id"]
        async with running.client() as client:
            tooled = (await client.call_tool("which", {})).data
    assert routed == tooled


async def test_resolve_outside_a_call_refuses_a_transient() -> None:
    mcp = QuickMCP("t", environ={})
    mcp.transient(Counter)
    with pytest.raises(
        LookupError, match=r"Counter is a transient: mcp.resolve\(\) outside a call"
    ):
        await mcp.resolve(Counter)


async def test_resolve_outside_a_call_refuses_a_session() -> None:
    mcp = QuickMCP("t", environ={})
    mcp.transient(Workspace, workspace)
    mcp.session(Counter, by=Workspace, ttl=60)
    with pytest.raises(
        LookupError,
        match=r"Counter is a session: mcp.resolve\(\) outside a call resolves only "
        r"what lives until shutdown",
    ):
        await mcp.resolve(Counter)


_DEFERRED = (
    "" if sys.version_info >= (3, 14) else "from __future__ import annotations\n"
)


async def test_another_servers_call_counts_as_outside_a_call() -> None:
    mine = QuickMCP("mine", environ={})
    mine.transient(Counter)
    other = QuickMCP("other", environ={})

    @other.tool
    async def probe() -> str:
        """Resolves on the other server, inside the other server's call."""
        try:
            await mine.resolve(Counter)
        except LookupError as error:
            return str(error)
        return "resolved"

    async with Client(other.server) as client:
        said = (await client.call_tool("probe", {})).data
    assert "Counter is a transient: mcp.resolve() outside a call" in said


async def test_a_factory_return_annotation_is_never_evaluated_without_the_future_import() -> (
    None
):
    namespace: dict = {"Grid": Grid}
    source = _DEFERRED + (
        "class Later: ...\n"
        "def build(grid: Grid) -> Later:\n"
        '    return "built"\n'
        "del Later\n"
    )
    # dont_inherit: this module's `from __future__ import annotations` must not apply.
    # 3.14 defers annotations on its own (PEP 649); before it, the import does.
    exec(compile(source, "<factory>", "exec", dont_inherit=True), namespace)
    mcp = QuickMCP("t", environ={})
    mcp.singleton(Grid, Grid)
    mcp.singleton(object, namespace["build"])
    assert await mcp.resolve(object) == "built"


async def test_a_factory_with_an_unknown_parameter_annotation_is_a_name_error() -> None:
    namespace: dict = {}
    exec(
        compile(
            _DEFERRED + "def build(grid: Nowhere): ...\n",
            "<factory>",
            "exec",
            dont_inherit=True,
        ),
        namespace,
    )
    mcp = QuickMCP("t", environ={})
    mcp.singleton(object, namespace["build"])
    with pytest.raises(NameError):
        await mcp.resolve(object)


async def test_resolve_returns_an_override_and_a_section() -> None:
    mcp = QuickMCP("t", environ={})
    mcp.transient(Counter)
    mine = Counter()
    mcp.override(Counter, mine)
    assert await mcp.resolve(Counter) is mine
    assert await mcp.resolve(ServingSettings) is mcp.config.serving


async def test_resolve_inside_a_tool_shares_the_calls_transient() -> None:
    mcp = QuickMCP("t", environ={})
    mcp.transient(Counter)

    @mcp.tool
    async def same(counter: Inject[Counter]) -> bool:
        """Whether resolve() hands this call's transient back."""
        return await mcp.resolve(Counter) is counter

    async with Client(mcp.server) as client:
        assert (await client.call_tool("same", {})).data is True


async def test_resolve_of_an_unknown_key_names_it() -> None:
    mcp = QuickMCP("t", environ={})
    with pytest.raises(
        LookupError, match="Counter is not registered with this QuickMCP"
    ):
        await mcp.resolve(Counter)


def test_a_name_of_a_subscripted_key_names_its_argument():
    assert kubed.mcp.container.name_of(list[int]) == "list[int]"
