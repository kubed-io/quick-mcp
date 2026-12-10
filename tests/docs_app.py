"""A server for test_docs: tools, a section with a secret, lists, a map and unions, and
two routes, one with parameters."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, SecretStr
from pydantic import Field as Described
from starlette.requests import Request
from starlette.responses import JSONResponse

from kubed.mcp import Config, Field, QuickMCP, config
from kubed.mcp.openapi import Param
from kubed.mcp.resources import Library, collection, item, special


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


class Hook(BaseModel):
    """A hook to call."""

    model_config = ConfigDict(extra="forbid")

    name: str = Described(description="The hook's name.")
    url: str = "https://example.com/hook"


class Local(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["local"] = "local"
    path: str = Described("/var/lib/docs", description="The folder.")


class Remote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["remote"] = "remote"
    host: str = Described(description="The host.")


@config("backend")
class Backend(Config):
    """Where the backend lives."""

    pool: Pool = Pool()

    token: SecretStr = Field(SecretStr("hunter2-default"), doc="The backend token.")
    url: str = Field("https://example.com", doc="The backend URL.")
    hooks: list[Hook] = Field([], doc="The hooks.")
    named: dict[str, Hook] = Field({}, doc="The hooks, by name.")
    store: Local | Remote = Field(Local(), doc="Where it stores.")
    stores: list[Annotated[Local | Remote, Described(discriminator="kind")]] = Field(
        [], doc="Where else it stores."
    )


class Mail(Library):
    """The mail.

    Read it all.
    """

    scheme = "mail"

    @collection("inbox", description="The mail.")
    def inbox(self, caller):
        return []

    @item(
        "inbox/{message_id}", description="One message.", mime_type="application/json"
    )
    def message(self, caller, message_id):
        return None

    @special("inbox/_next", description="Takes the next one.", listed=False)
    def next(self, caller):
        return ""


class Bare(Library):
    scheme = "bare"

    @item("x/{y}")
    def one(self, caller, y):
        return None


def make(libraries: bool = False) -> QuickMCP:
    mcp = QuickMCP("docs", environ={}, distribution=None, sections=[Backend])

    @mcp.tool
    def click(selector: Sel, n: int = 1) -> str:
        """Click an element."""
        return ""

    @mcp.tool
    def find(css: str | None = None, ids: list[int] | None = None) -> str:
        """Find elements."""
        return ""

    @mcp.tool
    def run(
        target: Sel,
        flows: list[Flow],
        saved: dict[str, Saved],
        store: Local | Remote,
        stores: list[Local | Remote] | None = None,
    ) -> str:
        """Run flows."""
        return ""

    @mcp.route(
        "PUT", "/flows/{name}", body=Flow, response=Saved, errors={404: "No such flow."}
    )
    async def save_flow(request: Request) -> JSONResponse:
        """Save a flow."""
        return JSONResponse({})

    @mcp.route(
        "GET",
        "/flows",
        response=list[Saved],
        parameters=[
            Param(
                "Api-Version",
                in_="header",
                schema={"type": "string", "enum": ["1"]},
                required=True,
                description="The API version.",
            ),
            Param("status", description="Only the flows in this state."),
        ],
    )
    async def list_flows(request: Request) -> JSONResponse:
        """List the flows."""
        return JSONResponse([])

    if libraries:
        mcp.add_library(Mail())
        mcp.add_library(Bare())
    return mcp


mcp = make()
with_libraries = make(libraries=True)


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


def resources(server, document):
    return {"Resources.md": "x"}
