"""Puts the MCP server together from the tools and the identity of its callers."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version
from inspect import cleandoc

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from pydantic import AnyHttpUrl

from flowforge.calls import App
from flowforge.identity import FixedTokens
from flowforge.signin import SignIn
from flowforge.tools import INSTRUCTIONS, TOOLS

# For fixed tokens alone. The SDK checks bearer tokens only with OAuth settings, and those need an
# issuer. Without a resource_server_url it is never shown to a client.
NO_OAUTH = AuthSettings(issuer_url=AnyHttpUrl("http://localhost"), resource_server_url=None)


def oauth(sign_in: SignIn) -> AuthSettings:
    # From a mapping, because an AnyHttpUrl made here would end in a slash and `origin` does not.
    return AuthSettings.model_validate(
        {
            "issuer_url": sign_in.origin,
            "resource_server_url": sign_in.resource,
            "validate_token_resource": True,
            "client_registration_options": ClientRegistrationOptions(enabled=True),
            "revocation_options": RevocationOptions(enabled=True),
        }
    )


def build_server(app: App) -> MCPServer[App]:
    @asynccontextmanager
    async def lifespan(_: MCPServer[App]) -> AsyncIterator[App]:
        yield app

    sign_in = app.caller if isinstance(app.caller, SignIn) else None
    tokens = app.caller if isinstance(app.caller, FixedTokens) else None
    server = MCPServer(
        "flowforge",
        version=version("flowforge-mcp"),
        instructions=cleandoc(INSTRUCTIONS),
        lifespan=lifespan,
        auth_server_provider=sign_in,
        token_verifier=tokens,
        auth=oauth(sign_in) if sign_in else NO_OAUTH if tokens else None,
    )
    for tool, annotations in TOOLS.items():
        server.add_tool(tool, description=cleandoc(tool.__doc__ or ""), annotations=annotations)
    return server
