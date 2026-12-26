"""One process and one port for everything: MCP at /mcp, sign-in, REST under /api and the page."""

import socket
import sys
from collections.abc import Callable, Sequence
from ipaddress import ip_address
from urllib.parse import urlsplit

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from flowforge import web
from flowforge.calls import App
from flowforge.identity import FixedTokens
from flowforge.server import build_server
from flowforge.signin import SignIn, sign_in_route
from flowforge.store import Store, StoreBusy


def serve(
    store: Store,
    host: str,
    port: int,
    *,
    fixed_tokens: FixedTokens | None = None,
    public_url: str | None = None,
    demo_passwords: bool = False,
    with_page: bool = False,
    client_names: Sequence[str] = (),
    always_use_tokens: bool = False,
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
        url = f"http://{own_name}:{port}"
        with_page = with_page or bound.is_loopback
        # A public address or another name means that something passes requests on from elsewhere.
        only_here = bound.is_loopback and public_url is None and not client_names
        demo_passwords = demo_passwords or only_here

        origin = public_url or _local_origin(host, address, port)
        caller: SignIn | FixedTokens
        if origin:
            caller = SignIn(store, origin, demo_passwords=demo_passwords, fixed_tokens=fixed_tokens)
        elif fixed_tokens:
            caller = fixed_tokens
        else:
            sys.exit(
                f"flowforge: nobody could sign in at {url}, because passwords would cross the "
                "network without TLS. Put a proxy with TLS in front and name its address with "
                "--public-url https://NAME. For scripts, you can set FLOWFORGE_TOKENS instead."
            )

        names = [own_name, *web.LOCAL_NAMES, *client_names]
        origins = [f"http://{name}{end}" for name in names for end in ("", ":*")]
        if public_url:
            names.append(urlsplit(public_url).hostname or "")
            origins.append(public_url)
        names = list(dict.fromkeys(names))

        def build(stopping: Callable[[], bool]) -> Starlette:
            # The app of the SDK is the outer one, because it has to run its own start and stop.
            site = build_server(
                App(store, caller, always_use_tokens=always_use_tokens)
            ).streamable_http_app(
                transport_security=TransportSecuritySettings(
                    allowed_hosts=[*names, *(f"{name}:*" for name in names)],
                    allowed_origins=origins,
                )
            )
            if isinstance(caller, SignIn):
                site.routes.append(sign_in_route(caller))
            for route in site.routes:
                # The SDK checks the Host header of /mcp, but not of its OAuth endpoints.
                if isinstance(route, Route) and route.path != "/mcp":
                    route.app = TrustedHostMiddleware(
                        route.app, allowed_hosts=names, www_redirect=False
                    )
            site.add_exception_handler(StoreBusy, _busy)
            site.add_middleware(_BusyWhileSigningIn)  # the last one added is the first one to run
            site.mount("/", web.create_app(store, stopping, names, with_page=with_page))
            return site

        mcp = f"MCP: {origin or url}/mcp"
        page = (
            f"Open {url}"
            if with_page
            else "The page and REST are off, because others can reach this address. "
            "--with-page serves them to everyone who can."
        )
        if public_url:
            mcp += f", which the proxy has to pass on to {url}"
        if public_url and with_page:
            page += (
                ". The page and REST show all data without a login, so the proxy must not pass on "
                "anything but /mcp and the sign-in addresses in README.md."
            )
        print(f"{mcp}\n{page}\n{_sign_in_line(origin, demo_passwords)}", flush=True)
        web.run(build, listener)


def _local_origin(host: str, address: str, port: int) -> str | None:
    """Without TLS, OAuth is only safe on this machine, and the SDK accepts just these two names."""
    if address != web.HOST:
        return None
    return f"http://{host if host in web.LOCAL_NAMES else web.HOST}:{port}"


def _sign_in_line(origin: str | None, demo_passwords: bool) -> str:
    if origin is None:
        return "Sign-in is off without --public-url. Only the tokens in FLOWFORGE_TOKENS work."
    passwords = (
        "The public demo password is accepted for users without a password of their own."
        if demo_passwords
        else "The demo password is refused, because others can reach this server. "
        "Set passwords with: flowforge set-password USER"
    )
    return f"Sign-in: clients have to use {origin}/mcp exactly. {passwords}"


class _BusyWhileSigningIn:
    """The SDK looks up the token of a request in a middleware, and what that raises never comes to
    an exception handler."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await self._app(scope, receive, send)
        except StoreBusy as error:
            answer = await _busy(Request(scope), error)
            await answer(scope, receive, send)


async def _busy(_request: Request, _error: Exception) -> Response:
    """For the OAuth endpoints, and for /mcp when the token could not be looked up. Tools, the
    sign-in page and REST answer in their own way."""
    problem = "Another process is using the database, so nothing was changed. Try again shortly."
    answer = {"error": "temporarily_unavailable", "error_description": problem}
    return JSONResponse(answer, status_code=503, headers={"Retry-After": "1"})
