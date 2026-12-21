"""Puts the MCP server together from the tools and the identity of its callers."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version
from inspect import cleandoc

from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from pydantic import AnyHttpUrl

from flowforge.calls import App
from flowforge.identity import BearerTokens
from flowforge.tools import INSTRUCTIONS, TOOLS

# The SDK checks bearer tokens only with OAuth settings, and those need an issuer. Without a
# resource_server_url it is never shown to a client.
NO_OAUTH = AuthSettings(issuer_url=AnyHttpUrl("http://localhost"), resource_server_url=None)


def build_server(app: App) -> MCPServer[App]:
    @asynccontextmanager
    async def lifespan(_: MCPServer[App]) -> AsyncIterator[App]:
        yield app

    tokens = app.caller if isinstance(app.caller, BearerTokens) else None
    server = MCPServer(
        "flowforge",
        version=version("flowforge-mcp"),
        instructions=cleandoc(INSTRUCTIONS),
        lifespan=lifespan,
        token_verifier=tokens,
        auth=NO_OAUTH if tokens else None,
    )
    for tool, annotations in TOOLS.items():
        server.add_tool(tool, description=cleandoc(tool.__doc__ or ""), annotations=annotations)
    return server
