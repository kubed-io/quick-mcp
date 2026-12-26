"""The caller in a task=True tool's worker, and in a work function (AUTH-12)."""

from __future__ import annotations

import asyncio

import anyio
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import Middleware
from fastmcp_tasks.client import call_tool_task
from fastmcp_tasks.context import TaskContextSnapshot
from gateway_server import over_http

from kubed.mcp import Inject, QuickMCP
from kubed.mcp._signin import encode
from kubed.mcp.auth import Principal, TokenAuth, principal
from kubed.mcp.tasks import Docket, TasksComponent

pytestmark = pytest.mark.unit

BEARER = {"Authorization": "Bearer s3cret"}
TOKEN = {"AUTH_TOKEN": "s3cret"}
ANONYMOUS = {"kind": "anonymous", "subject": "anonymous"}
ADMIN = {"kind": "token", "subject": "admin"}


def _tasks(environ: dict[str, str], work=()) -> QuickMCP:
    """A signed-in server whose task tools answer with their caller."""
    mcp = QuickMCP(
        "t", components=[TasksComponent(work=work), TokenAuth()], environ=environ
    )

    @mcp.tool(task=True)
    async def whoami(who: Inject[Principal]) -> dict:
        return {"kind": who.kind, "subject": who.subject}

    @mcp.tool(task=True)
    async def found() -> dict:
        return {"principal": principal()}

    return mcp


async def _whoami(client: Client) -> dict:
    return (await (await call_tool_task(client, "whoami")).result()).data


async def test_a_worker_has_the_tokens_principal():  # AUTH-12
    with anyio.fail_after(20):
        async with over_http(_tasks(TOKEN), headers=BEARER) as client:
            assert await _whoami(client) == ADMIN


async def test_a_worker_over_http_with_nothing_set_is_anonymous():  # AUTH-12
    with anyio.fail_after(20):
        async with over_http(_tasks({})) as client:
            assert await _whoami(client) == ANONYMOUS


@pytest.mark.parametrize(
    ("environ", "bearer", "expected"),
    [({}, {}, ANONYMOUS), (TOKEN, BEARER, ADMIN)],
)
async def test_a_client_cannot_send_the_principal(
    environ, bearer, expected
):  # AUTH-12, Review Focus 1
    forged = {"X-Kubed-Principal": encode(Principal("oidc", "mallory"))}
    with anyio.fail_after(20):
        async with over_http(_tasks(environ), headers={**bearer, **forged}) as client:
            assert await _whoami(client) == expected


async def test_a_worker_whose_request_carried_no_principal_has_none():  # AUTH-12
    class Strip(Middleware):
        async def on_call_tool(self, context, call_next):
            request = get_http_request()
            headers = request.scope["headers"]
            headers[:] = [(k, v) for k, v in headers if k != b"x-kubed-principal"]
            request.__dict__.pop("_headers", None)
            return await call_next(context)

    mcp = _tasks({})
    mcp.add_middleware(Strip())
    with anyio.fail_after(20):
        async with over_http(mcp) as client:
            task = await call_tool_task(client, "found")
            assert (await task.result()).data == {"principal": None}
            failing = await call_tool_task(client, "whoami")
            with pytest.raises(ToolError, match=r"parameter\(s\): who"):
                await failing.result()


async def test_a_worker_whose_snapshot_was_lost_has_none(monkeypatch):  # AUTH-12
    def lost(cls, raw):
        raise ValueError("the store lost it")

    # FastMCP runs the task anyway, with no headers restored.
    monkeypatch.setattr(TaskContextSnapshot, "from_json", classmethod(lost))
    with anyio.fail_after(20):
        async with over_http(_tasks(TOKEN), headers=BEARER) as client:
            task = await call_tool_task(client, "found")
            assert (await task.result()).data == {"principal": None}


async def test_a_worker_off_http_is_anonymous():  # AUTH-12, AUTH-5
    with anyio.fail_after(20):
        async with Client(_tasks(TOKEN).server) as client:
            assert await _whoami(client) == ANONYMOUS


async def test_a_work_function_has_no_principal():  # AUTH-12, TSK-9
    seen: list[Principal | None] = []
    done = asyncio.Event()

    async def record() -> None:
        seen.append(principal())
        done.set()

    mcp = _tasks(TOKEN, work=[record])

    @mcp.tool
    async def enqueue(docket: Inject[Docket]) -> bool:
        await docket.add(record)()
        return True

    with anyio.fail_after(20):
        async with Client(mcp.server) as client:
            await client.call_tool("enqueue")
            await asyncio.wait_for(done.wait(), 5)
    assert seen == [None]
