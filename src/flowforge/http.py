"""One process and one port for everything: MCP at /mcp, REST under /api and the page at /."""

import socket
from collections.abc import Callable

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from flowforge import web
from flowforge.server import App, build_server

ANY_ADDRESS = "0.0.0.0"


def serve(app: App, host: str, port: int) -> None:
    """Raises OSError when the address cannot be used."""
    names = web.LOCAL_NAMES if host in (ANY_ADDRESS, *web.LOCAL_NAMES) else (host, *web.LOCAL_NAMES)

    def build(stopping: Callable[[], bool]) -> Starlette:
        # The app of the SDK is the outer one, because it has to run its own start and stop.
        site = build_server(app).streamable_http_app(
            transport_security=TransportSecuritySettings(
                allowed_hosts=[*names, *(f"{name}:*" for name in names)],
                allowed_origins=[f"http://{name}{port}" for name in names for port in ("", ":*")],
            )
        )
        site.mount("/", web.create_app(app.store, stopping, names))
        return site

    with socket.create_server((host, port)) as listener:
        shown = web.HOST if host == ANY_ADDRESS else host
        url = f"http://{shown}:{listener.getsockname()[1]}"
        print(f"MCP: {url}/mcp\nOpen {url}", flush=True)
        web.run(build, listener)
