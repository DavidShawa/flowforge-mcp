"""One process and one port for everything: MCP at /mcp, REST under /api and the page at /."""

import socket
from collections.abc import Callable, Sequence
from ipaddress import ip_address

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from flowforge import web
from flowforge.calls import App
from flowforge.server import build_server


def serve(
    app: App, host: str, port: int, *, with_page: bool = False, client_names: Sequence[str] = ()
) -> None:
    """Raises OSError when the address cannot be used.

    The page and REST need no login, and a Host header is easy to fake. So on an address that other
    machines reach, they are only there when `with_page` asks for them.
    """
    with socket.create_server((host, port)) as listener:
        # What the listener got, because a name or a short form can stand for any address.
        address, port = listener.getsockname()
        bound = ip_address(address)
        own_name = web.HOST if bound.is_unspecified else host
        names = list(dict.fromkeys([own_name, *web.LOCAL_NAMES, *client_names]))
        with_page = with_page or bound.is_loopback

        def build(stopping: Callable[[], bool]) -> Starlette:
            # The app of the SDK is the outer one, because it has to run its own start and stop.
            site = build_server(app).streamable_http_app(
                transport_security=TransportSecuritySettings(
                    allowed_hosts=[*names, *(f"{name}:*" for name in names)],
                    allowed_origins=[f"http://{name}{end}" for name in names for end in ("", ":*")],
                )
            )
            site.mount("/", web.create_app(app.store, stopping, names, with_page=with_page))
            return site

        url = f"http://{own_name}:{port}"
        page = (
            f"Open {url}"
            if with_page
            else "The page and REST are off, because others can reach this address. "
            "--with-page serves them to everyone who can."
        )
        print(f"MCP: {url}/mcp\n{page}", flush=True)
        web.run(build, listener)
