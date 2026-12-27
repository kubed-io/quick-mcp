"""Component health and the ``/started`` and ``/health`` probes."""

from __future__ import annotations

import inspect
import logging
import math

import anyio
import httpx2 as httpx
import pytest
from jsonschema import Draft202012Validator
from openapi_spec_validator import validate
from pydantic import BaseModel, ConfigDict, SecretStr
from starlette.testclient import TestClient

from kubed.mcp import (
    Component,
    Config,
    ConfigError,
    Field,
    QuickMCP,
    Readiness,
    config,
    config_schema,
    load_config,
)
from kubed.mcp.health import HealthComponent, _quiet_probes
from kubed.mcp.openapi import OpenAPI

pytestmark = pytest.mark.unit

# What the telemetry built-in reports with its signals off.
OFF = {"signals": []}
# What the store built-in reports on a default server named "t".
STORE = {"engine": "memory", "prefix": "t"}


@config("backend")
class BackendSettings(Config):
    url: str = Field("https://backend.example.com", doc="Where it is.")


class BackendHealth(BaseModel):
    url: str


class Backend(Component):
    section = BackendSettings
    health_model = BackendHealth

    def health(self, section):
        return BackendHealth(url=section.url)


class Plain(Component):
    def health(self, section):
        return {"up": True}


class Plain2(Plain):
    pass


Plain2.__name__ = "Plain"


class Raising(Component):
    def health(self, section):
        raise RuntimeError("secret")


class Named(Component):
    name = "backends"

    def health(self, section):
        return {"n": 1}


class Unnamed(Component):
    def health(self, section):
        return {"n": 2}


def _server(*components, **options) -> QuickMCP:
    return QuickMCP("t", environ={}, components=list(components), **options)


def test_started_is_503_until_every_start_has_returned() -> None:
    app = _server(Backend()).server.http_app()
    client = TestClient(app)
    first = client.get("/started")
    assert (first.status_code, first.json()) == (503, {"status": "starting"})
    with TestClient(app) as running:
        answer = running.get("/started")
        assert (answer.status_code, answer.json()) == (200, {"status": "started"})
    assert client.get("/started").status_code == 503


async def test_a_start_still_running_keeps_started_at_503() -> None:
    gate = anyio.Event()

    class Slow(Component):
        async def start(self, section):
            await gate.wait()

    app = _server(Slow()).server.http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        done = anyio.Event()

        async def enter() -> None:
            async with app.router.lifespan_context(app):
                await done.wait()

        async with anyio.create_task_group() as tg:
            tg.start_soon(enter)
            await anyio.sleep(0.05)
            assert (await client.get("/started")).status_code == 503
            gate.set()
            await anyio.sleep(0.05)
            assert (await client.get("/started")).status_code == 200
            done.set()


def test_health_reports_each_component() -> None:
    mcp = _server(Backend(), version="1.2.3")
    with TestClient(mcp.server.http_app()) as client:
        answer = client.get("/health")
    assert answer.status_code == 200
    assert answer.json() == {
        "status": "ok",
        "name": "t",
        "version": "1.2.3",
        "components": {
            "telemetry": OFF,
            "store": STORE,
            "backend": {"url": "https://backend.example.com"},
        },
    }


def test_a_component_without_a_section_is_keyed_by_its_class() -> None:
    mcp = _server(Plain(), Plain2())
    with TestClient(mcp.server.http_app()) as client:
        components = client.get("/health").json()["components"]
    assert components == {
        "telemetry": OFF,
        "store": STORE,
        "Plain": {"up": True},
        "Plain-2": {"up": True},
    }


def test_a_name_keys_a_component_over_its_class() -> None:
    mcp = _server(Named(), Unnamed())
    with TestClient(mcp.server.http_app()) as client:
        components = client.get("/health").json()["components"]
    assert components == {
        "telemetry": OFF,
        "store": STORE,
        "backends": {"n": 1},
        "Unnamed": {"n": 2},
    }


def test_a_health_that_raises_is_failed_and_logged_by_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mcp = _server(Raising())
    with (
        caplog.at_level(logging.ERROR, logger="kubed.mcp.health"),
        TestClient(mcp.server.http_app()) as client,
    ):
        answer = client.get("/health")
    assert answer.json()["components"] == {
        "telemetry": OFF,
        "store": STORE,
        "Raising": {"status": "failed", "detail": None},
    }
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert [r.getMessage() for r in errors] == ["Raising health() raised RuntimeError"]
    assert "secret" not in caplog.text


class _Pass(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: SecretStr = Field(references="optional")


@config()
class _Referenced(Config):
    token: SecretStr | None = None
    backends: list[_Pass] = Field(default_factory=list)


def test_health_counts_failed_reads_by_item(tmp_path) -> None:  # HLT-11
    (tmp_path / "token").write_text("t")
    (tmp_path / "a").write_text(" \n")  # blank counts as missing (CFG-28)
    file = tmp_path / "config.yaml"
    file.write_text(
        f"token: file://{tmp_path}/token\n"
        f"backends: [{{password: file://{tmp_path}/a}}, {{password: file://{tmp_path}/b}}]\n"
    )
    loaded = load_config(sections=[_Referenced], environ={"CONFIG_FILE": str(file)})
    mcp = QuickMCP("t", loaded=loaded)
    with TestClient(mcp.server.http_app()) as client:
        assert client.get("/health").json()["config"] == {
            "connections": ["env://", "file://"],
            "failed": {"backends": 2},
        }
        (tmp_path / "a").write_text("a")
        (tmp_path / "b").write_text("b")
        # The probe reads nothing: until a secret is read, its last read stands.
        assert client.get("/health").json()["config"]["failed"] == {"backends": 2}
        loaded.config.backends[0].password.get_secret_value()
        assert client.get("/health").json()["config"]["failed"] == {"backends": 1}


def test_health_lists_registered_prefixes() -> None:  # HLT-4, HLT-11
    mcp = _server()
    with TestClient(mcp.server.http_app()) as client:
        assert "config" not in client.get("/health").json()
    mcp = _server()
    mcp.add_connection("https://user:pw@flows.example.com/", settings=None)
    mcp.add_connection("op://", settings=None)
    with TestClient(mcp.server.http_app()) as client:
        assert client.get("/health").json()["config"] == {
            "connections": [
                "env://",
                "file://",
                "https://***@flows.example.com/",
                "op://",
            ],
            "failed": {},
        }


def test_health_counts_a_held_reference_and_reads_nothing(tmp_path) -> None:
    from test_connections import Vault

    from kubed.mcp._connections import PROVIDERS

    for kept in (Vault.ANSWERS, Vault.BUILT, Vault.READS):
        kept.clear()
    file = tmp_path / "config.yaml"
    file.write_text("backends: [{password: op://v/p}]\n")
    loaded = load_config(sections=[_Referenced], environ={"CONFIG_FILE": str(file)})
    with PROVIDERS.add("vault", Vault):
        mcp = QuickMCP("t", loaded=loaded)
        mcp.add_connection("op://", settings=None, provider="vault")
        with TestClient(mcp.server.http_app()) as client:
            for _ in range(3):
                answer = client.get("/health").json()["config"]
    # The start's read found nothing, which an "optional" item lets pass (CFG-28).
    assert answer == {
        "connections": ["env://", "file://", "op://"],
        "failed": {"backends": 1},
    }
    assert len(Vault.READS) == 1


def test_health_never_calls_ready() -> None:
    class Hung(Component):
        async def ready(self, section):
            raise AssertionError("ready was called")

        def health(self, section):
            return {"ok": 1}

    with TestClient(_server(Hung()).server.http_app()) as client:
        answer = client.get("/health")
    assert answer.status_code == 200
    assert answer.json()["components"] == {
        "telemetry": OFF,
        "store": STORE,
        "Hung": {"ok": 1},
    }


def test_the_default_members_report_nothing() -> None:
    assert Component().health(None) is None
    assert anyio.run(Component().ready, None) is None
    assert Readiness(status="ok").detail is None


async def test_the_probes_are_described_and_public() -> None:
    mcp = _server(Backend())
    doc = await OpenAPI(mcp).document()
    validate(doc)
    started = doc["paths"]["/started"]["get"]
    assert sorted(started["responses"]) == ["200", "503"]
    ok = doc["paths"]["/health"]["get"]["responses"]["200"]
    ref = ok["content"]["application/json"]["schema"]["$ref"]
    assert ref == "#/components/schemas/Health"
    health = doc["components"]["schemas"]["Health"]
    components = doc["components"]["schemas"][
        health["properties"]["components"]["$ref"].rsplit("/", 1)[1]
    ]
    assert "backend" in components["properties"]
    assert "BackendHealth" in str(components["properties"]["backend"])
    assert "BackendHealth" in doc["components"]["schemas"]
    assert doc["paths"]["/health"]["get"]["tags"] == ["probes"]
    # HLT-11: the config key is described, and optional.
    assert "HealthConfig" in doc["components"]["schemas"]
    assert "config" in health["properties"]
    assert "config" not in health["required"]


def test_the_probes_log_no_access_line() -> None:
    _quiet_probes()
    _quiet_probes()
    access = logging.getLogger("uvicorn.access")
    assert len([f for f in access.filters if type(f).__name__ == "_ProbeFilter"]) == 1

    def record(path: str) -> logging.LogRecord:
        return logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:1", "GET", path, "1.1", 200),
            None,
        )

    assert not access.filter(record("/ready?x=1"))
    assert not access.filter(record("/started"))
    assert not access.filter(record("/health"))
    assert access.filter(record("/flows/a"))


def test_the_defaults_are_5_and_2() -> None:  # HLT-9
    params = inspect.signature(HealthComponent).parameters
    assert set(params) == {"ready_timeout", "ready_ttl"}
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in params.values())
    assert (params["ready_timeout"].default, params["ready_ttl"].default) == (5, 2)
    assert HealthComponent().name == "health"
    assert HealthComponent.section is None
    HealthComponent(ready_timeout=0.2, ready_ttl=0)


@pytest.mark.parametrize(
    ("kwargs", "text"),
    [
        (
            {"ready_timeout": 0},
            "ready_timeout= must be a finite number of seconds above 0, got 0",
        ),
        (
            {"ready_timeout": -1},
            "ready_timeout= must be a finite number of seconds above 0, got -1",
        ),
        (
            {"ready_timeout": math.nan},
            "ready_timeout= must be a finite number of seconds above 0, got nan",
        ),
        (
            {"ready_timeout": math.inf},
            "ready_timeout= must be a finite number of seconds above 0, got inf",
        ),
        (
            {"ready_timeout": True},
            "ready_timeout= takes a number of seconds, got bool",
        ),
        (
            {"ready_timeout": "5"},
            "ready_timeout= takes a number of seconds, got str",
        ),
        (
            {"ready_ttl": -1},
            "ready_ttl= must be a finite number of seconds, 0 or more, got -1",
        ),
        (
            {"ready_ttl": math.nan},
            "ready_ttl= must be a finite number of seconds, 0 or more, got nan",
        ),
        (
            {"ready_ttl": math.inf},
            "ready_ttl= must be a finite number of seconds, 0 or more, got inf",
        ),
        ({"ready_ttl": True}, "ready_ttl= takes a number of seconds, got bool"),
        (
            {"ready_timeout": 10**400},
            f"ready_timeout= is too large, got {10**400!r}",
        ),
        (
            {"ready_ttl": 10**400},
            f"ready_ttl= is too large, got {10**400!r}",
        ),
        (
            {"ready_timeout": -(10**400)},
            "ready_timeout= must be a finite number of seconds above 0, "
            f"got {-(10**400)!r}",
        ),
        (
            {"ready_ttl": -(10**400)},
            "ready_ttl= must be a finite number of seconds, 0 or more, "
            f"got {-(10**400)!r}",
        ),
    ],
)
def test_a_bad_value_is_a_value_error(kwargs, text) -> None:  # HLT-9
    with pytest.raises(ValueError) as caught:
        HealthComponent(**kwargs)
    assert str(caught.value) == text


def test_one_health_component_serves_one_server() -> None:  # HLT-9
    h = HealthComponent(ready_ttl=0)
    QuickMCP("a", environ={}, components=[h])
    with pytest.raises(ValueError) as caught:
        QuickMCP("b", environ={}, components=[h])
    assert str(caught.value) == (
        "this HealthComponent already serves another server's probes: "
        "give each server its own"
    )


def test_there_is_no_health_section_or_env() -> None:  # HLT-9, CFG-21
    assert "health" not in config_schema()["properties"]
    assert "HealthSettings" not in config_schema()["$defs"]
    assert "health" not in type(QuickMCP("t", environ={}).config).model_fields
    with pytest.raises(ConfigError) as caught:
        QuickMCP("t", environ={"HEALTH_READY_TTL": "17"})
    assert (
        "  the environment (env HEALTH_READY_TTL): no item reads it any more; "
        "pass HealthComponent(ready_ttl=...) in components="
    ) in str(caught.value)
    assert "17" not in str(caught.value)
    with pytest.raises(ConfigError) as caught:
        QuickMCP("t", environ={}, argv=["--health-ready-ttl", "0"])
    assert "--health-ready-ttl" in str(caught.value)
    assert "no item takes this flag" in str(caught.value)
    with pytest.raises(ImportError):
        exec("from kubed.mcp import HealthSettings", {})


def test_a_servers_own_instance_takes_the_built_ins_place() -> None:  # HLT-9
    own = HealthComponent(ready_ttl=30)
    mcp = QuickMCP("t", environ={}, components=[Backend(), own])
    assert [type(c).__name__ for c, _ in mcp._parts] == [
        "_ServerComponent",
        "_TelemetryComponent",
        "_DeliveryComponent",
        "_LoggingComponent",
        "_OpenAPIComponent",
        "HealthComponent",
        "_RedisComponent",
        "_StoreComponent",
        "Backend",
    ]
    assert mcp._parts[5][0] is own
    doc = anyio.run(OpenAPI(mcp).document)
    names = doc["components"]["schemas"]["HealthComponents"]["properties"]
    assert list(names) == [
        "server",
        "telemetry",
        "delivery",
        "logging",
        "openapi",
        "health",
        "redis",
        "store",
        "backend",
    ]
    with TestClient(mcp.server.http_app()) as client:
        for path in ("/started", "/health", "/ready"):
            assert client.get(path).status_code == 200


def test_two_health_components_are_a_value_error() -> None:  # HLT-9
    text = (
        "components= holds 2 HealthComponent instances: "
        "pass one, which takes the health built-in's place"
    )
    with pytest.raises(ValueError) as caught:
        load_config(
            environ={}, components=[HealthComponent(), HealthComponent(ready_ttl=0)]
        )
    assert str(caught.value) == text
    h = HealthComponent()
    with pytest.raises(ValueError) as caught:
        QuickMCP("t", environ={}, components=[h, h])
    assert str(caught.value) == text
    load_config(environ={}, components=[HealthComponent()])


def test_a_route_on_a_probes_path_fails_the_start() -> None:
    mcp = _server()

    @mcp.server.custom_route("/health", methods=["GET"])
    async def mine(request):
        raise AssertionError

    with (
        pytest.raises(
            ValueError,
            match="route GET /health is served twice: the health built-in owns it",
        ),
        TestClient(mcp.server.http_app()),
    ):
        pass


def test_a_server_with_no_clash_starts() -> None:
    mcp = _server(Backend())

    @mcp.server.custom_route("/ping", methods=["GET"], include_in_schema=False)
    async def ping(request):
        raise AssertionError

    with TestClient(mcp.server.http_app()) as client:
        assert client.get("/health").status_code == 200


def test_an_invalid_health_model_is_failed_not_a_500(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Bad(Component):
        def health(self, section):
            return BackendHealth.model_construct(url=object())

    with (
        caplog.at_level(logging.ERROR, logger="kubed.mcp.health"),
        TestClient(_server(Bad()).server.http_app()) as client,
    ):
        answer = client.get("/health")
    assert answer.status_code == 200
    assert answer.json()["components"] == {
        "telemetry": OFF,
        "store": STORE,
        "Bad": {"status": "failed", "detail": None},
    }
    assert "Bad health() raised" in caplog.text


def test_telemetry_names_the_signals_that_are_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kubed.mcp import _builtins
    from kubed.mcp.telemetry import _Signals

    with TestClient(_server().server.http_app()) as client:
        assert client.get("/health").json()["components"]["telemetry"] == {
            "signals": []
        }
    monkeypatch.setattr(
        _builtins,
        "_start_signals",
        lambda name, settings: _Signals(None, otel=object()),
    )
    mcp = _server()
    with TestClient(mcp.server.http_app()) as client:
        got = client.get("/health").json()["components"]["telemetry"]
    assert got == {"signals": ["otel"]}


def test_server_and_delivery_report_nothing() -> None:
    with TestClient(_server().server.http_app()) as client:
        components = client.get("/health").json()["components"]
    assert "server" not in components
    assert "delivery" not in components


async def test_the_telemetry_report_is_typed_in_the_document() -> None:
    doc = await OpenAPI(_server()).document()
    validate(doc)
    schema = doc["components"]["schemas"]
    assert schema["TelemetryHealth"]["properties"]["signals"]["items"]["enum"] == [
        "profiles",
        "otel",
    ]


def test_the_probes_answer_without_a_token_under_auth() -> None:
    from fastmcp.server.auth import StaticTokenVerifier

    auth = StaticTokenVerifier(tokens={"a": {"client_id": "c", "scopes": []}})
    with TestClient(_server(auth=auth).server.http_app()) as client:
        codes = [
            client.get(path).status_code for path in ("/started", "/health", "/ready")
        ]
    assert codes == [200, 200, 200]


def test_a_failed_component_matches_its_typed_document() -> None:
    from jsonschema import Draft202012Validator

    class Both(Backend):
        def health(self, section):
            raise RuntimeError

    mcp = _server(Both())
    doc = anyio.run(OpenAPI(mcp).document)
    validate(doc)
    with TestClient(mcp.server.http_app()) as client:
        body = client.get("/health").json()
    assert body["components"]["backend"] == {"status": "failed", "detail": None}
    schema = {"components": doc["components"], "$ref": "#/components/schemas/Health"}
    Draft202012Validator(schema).validate(body)


def test_a_route_that_is_not_http_on_a_probe_path_is_the_clash_error() -> None:
    from starlette.routing import WebSocketRoute

    mcp = _server()

    async def socket(websocket):
        raise AssertionError

    mcp.server._additional_http_routes.append(WebSocketRoute("/health", socket))
    with (
        pytest.raises(ValueError, match="is served twice"),
        TestClient(mcp.server.http_app()),
    ):
        pass


def test_a_key_is_never_a_raw_field_name() -> None:
    class _Private(Component):
        def health(self, section):
            return {"n": 1}

    class Shadow(Component):
        name = "model_dump"

        def health(self, section):
            return {"n": 2}

    mcp = _server(_Private(), Shadow())
    doc = anyio.run(OpenAPI(mcp).document)
    validate(doc)
    names = doc["components"]["schemas"]["HealthComponents"]["properties"]
    assert {"_Private", "model_dump"} <= set(names)
    with TestClient(mcp.server.http_app()) as client:
        got = client.get("/health").json()["components"]
    assert got["_Private"] == {"n": 1}
    assert got["model_dump"] == {"n": 2}


def test_the_built_ins_are_keyed_by_their_section_names() -> None:
    mcp = QuickMCP("t", environ={})
    doc = anyio.run(OpenAPI(mcp).document)
    names = list(doc["components"]["schemas"]["HealthComponents"]["properties"])
    assert names == [
        "server",
        "telemetry",
        "delivery",
        "logging",
        "openapi",
        "health",
        "redis",
        "store",
    ]
    with TestClient(mcp.server.http_app()) as client:
        got = client.get("/health").json()["components"]
    assert "_OpenAPIComponent" not in got


def test_a_component_may_set_its_name_per_instance() -> None:
    first, second = Unnamed(), Unnamed()
    first.name, second.name = "east", "west"
    with TestClient(_server(first, second).server.http_app()) as client:
        got = client.get("/health").json()["components"]
    assert {"east", "west"} <= set(got)


def test_health_reads_the_version_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.metadata

    calls = []
    real = importlib.metadata.version
    monkeypatch.setattr(
        importlib.metadata, "version", lambda d: calls.append(d) or real(d)
    )
    with TestClient(_server(distribution="kubed-mcp").server.http_app()) as client:
        for _ in range(3):
            client.get("/health")
    assert calls.count("kubed-mcp") == 1


async def test_the_store_reports_its_engine_and_prefix() -> None:  # HLT-10
    doc = await OpenAPI(_server()).document()
    store = doc["components"]["schemas"]["StoreHealth"]
    assert set(store["properties"]) == {"engine", "prefix"}
    assert sorted(store["required"]) == ["engine", "prefix"]
    assert "StoreHealth" in str(
        doc["components"]["schemas"]["HealthComponents"]["properties"]["store"]
    )
    with TestClient(_server().server.http_app()) as client:
        body = client.get("/health").json()
    assert body["components"]["store"] == STORE
    schema = {"components": doc["components"], "$ref": "#/components/schemas/Health"}
    Draft202012Validator(schema).validate(body)
    based = QuickMCP("t", environ={"STORE_PREFIX": "base"})
    with TestClient(based.server.http_app()) as client:
        got = client.get("/health").json()["components"]["store"]
    assert got == {"engine": "memory", "prefix": "base"}
