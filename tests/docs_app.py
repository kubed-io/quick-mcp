"""A server for test_docs: a tool, a secret in a section, a route and nothing else."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, SecretStr
from starlette.requests import Request
from starlette.responses import JSONResponse

from kubed.mcp import Config, Field, QuickMCP, config


class Sel(BaseModel):
    css: str


class Flow(BaseModel):
    steps: list[str] = []
    name: str


class Saved(BaseModel):
    name: str


class Pool(BaseModel):
    model_config = ConfigDict(extra="forbid")

    size: int = 4


@config("backend")
class Backend(Config):
    """Where the backend lives."""

    pool: Pool = Pool()

    token: SecretStr = Field(SecretStr("hunter2-default"), doc="The backend token.")
    url: str = Field("https://example.com", doc="The backend URL.")


def make() -> QuickMCP:
    mcp = QuickMCP("docs", environ={}, distribution=None, sections=[Backend])

    @mcp.tool
    def click(selector: Sel, n: int = 1) -> str:
        """Click an element."""
        return ""

    @mcp.tool
    def find(css: str | None = None, ids: list[int] | None = None) -> str:
        """Find elements."""
        return ""

    @mcp.route(
        "PUT", "/flows/{name}", body=Flow, response=Saved, errors={404: "No such flow."}
    )
    async def save_flow(request: Request) -> JSONResponse:
        """Save a flow."""
        return JSONResponse({})

    return mcp


mcp = make()


def extra(server, document):
    """A page writer: one page naming the routes it was given."""
    return {"Actions.md": "# Actions\n\n" + ", ".join(sorted(document["paths"])) + "\n"}


def clash(server, document):
    return {"Tools.md": "mine\n"}


def other(server, document):
    return {"Actions.md": "again\n"}


def broken(server, document):
    raise RuntimeError("secret detail")


def bare(server, document):
    return {"Bare.md": "last line"}


def lower(server, document):
    return {"tools.md": "mine\n"}
