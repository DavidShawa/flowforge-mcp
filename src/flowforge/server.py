"""Puts the MCP server together from the tools, the resources, the prompts and its callers."""

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from importlib.metadata import version
from inspect import cleandoc
from typing import Any

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, GetPromptResult, InputRequiredResult
from pydantic import AnyHttpUrl, AnyUrl

from flowforge.calls import App, is_failure, serving
from flowforge.identity import FixedTokens
from flowforge.prompts import add_prompts
from flowforge.resources import CACHE_HINTS, add_completion, add_resources
from flowforge.signin import SignIn
from flowforge.subscriptions import Subscriptions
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


class Server(MCPServer[App]):
    """Says which request is being served, and sets isError."""

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[App, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        """Sets isError from the envelope, which the SDK would send as a success every time."""
        with serving(context):
            result = await super().call_tool(name, arguments, context)
        if isinstance(result, CallToolResult) and result.structured_content is not None:
            return result.model_copy(update={"is_error": is_failure(result.structured_content)})
        return result

    async def read_resource(
        self, uri: AnyUrl | str, context: Context[App, Any] | None = None
    ) -> Iterable[ReadResourceContents] | InputRequiredResult:
        with serving(context):
            return await super().read_resource(uri, context)

    async def get_prompt(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        context: Context[App, Any] | None = None,
    ) -> GetPromptResult | InputRequiredResult:
        with serving(context):
            return await super().get_prompt(name, arguments, context)


def build_server(app: App) -> MCPServer[App]:
    @asynccontextmanager
    async def lifespan(_: MCPServer[App]) -> AsyncIterator[App]:
        yield app

    sign_in = app.caller if isinstance(app.caller, SignIn) else None
    tokens = app.caller if isinstance(app.caller, FixedTokens) else None
    subscriptions = Subscriptions(app)
    server = Server(
        "flowforge",
        version=version("flowforge-mcp"),
        instructions=cleandoc(INSTRUCTIONS),
        lifespan=lifespan,
        auth_server_provider=sign_in,
        token_verifier=tokens,
        auth=oauth(sign_in) if sign_in else NO_OAUTH if tokens else None,
        cache_hints=CACHE_HINTS,
        subscriptions=subscriptions.bus,
        middleware=subscriptions.middleware,
    )
    for tool, annotations in TOOLS.items():
        server.add_tool(tool, description=cleandoc(tool.__doc__ or ""), annotations=annotations)
    add_resources(server, app)
    add_prompts(server, app)
    add_completion(server, app)
    return server
