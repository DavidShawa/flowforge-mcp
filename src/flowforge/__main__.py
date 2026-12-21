import argparse
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from flowforge.calls import App
from flowforge.core.directory import Principal, UserId
from flowforge.identity import read_tokens
from flowforge.server import build_server
from flowforge.store import Store, load_directory

HOST_NAME = re.compile(r"[A-Za-z0-9._-]+")


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="flowforge",
        description="Demo MCP server: an agent builds approval workflows, then runs them.",
        epilog="FLOWFORGE_DB names the SQLite file. The default is flowforge.db in this directory. "
        "FLOWFORGE_CONFIRM=token makes the MCP servers confirm with tokens, whatever the client "
        "supports. FLOWFORGE_TOKENS has the bearer tokens for serve-http, as "
        "alice=TOKEN,dana=TOKEN.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="serve MCP over stdio for the user named by FLOWFORGE_USER")
    http = commands.add_parser(
        "serve-http",
        help="serve MCP over HTTP for the users in FLOWFORGE_TOKENS, with the live page and REST",
    )
    http.add_argument("--port", type=int, default=8322, help="the default is %(default)s")
    http.add_argument(
        "--host",
        default="127.0.0.1",
        type=address,
        help="the IPv4 address to listen on, by default %(default)s. On an address that other "
        "machines can reach, only MCP and /health are served, unless you add --with-page",
    )
    http.add_argument(
        "--with-page",
        action="store_true",
        help="serve the page and REST on any address. They need no login, so this shows all data "
        "to anyone who can reach the port",
    )
    http.add_argument(
        "--allow-host",
        action="append",
        default=[],
        type=client_name,
        metavar="NAME",
        help="a host name or IPv4 address, without a port, that clients may use to reach this "
        "server. Repeat it for more. localhost, 127.0.0.1 and --host always work",
    )
    watch = commands.add_parser("watch", help="show every change live on a local web page")
    watch.add_argument("--port", type=int, default=8321, help="the default is %(default)s")
    commands.add_parser("reset", help="delete all processes and requests, keep the seed users")
    arguments = parser.parse_args(argv)

    path = Path(os.environ.get("FLOWFORGE_DB") or "flowforge.db")
    store = Store(path)
    match arguments.command:
        case "reset":
            store.reset()
            print(f"Reset {path}.")
        case "watch":
            from flowforge import web  # the MCP servers start faster without it

            store.initialize()
            print(f"Watching {path}.")
            try:
                web.serve(store, arguments.port)
            except OSError as error:
                sys.exit(f"flowforge: port {arguments.port} cannot be used: {error.strerror}.")
        case "serve":
            serve(store)
        case "serve-http":
            print(f"Serving {path}.")
            serve_http(
                store,
                arguments.host,
                arguments.port,
                with_page=arguments.with_page,
                client_names=arguments.allow_host,
            )


def serve(store: Store) -> None:
    user_id = os.environ.get("FLOWFORGE_USER")
    if not user_id:
        sys.exit("flowforge: set FLOWFORGE_USER to the id of the user to act for.")
    always_use_tokens = read_confirm()
    store.initialize()
    principal = find_principal(store, UserId(user_id))
    build_server(App(store, principal, always_use_tokens=always_use_tokens)).run("stdio")


def address(text: str) -> str:
    if ":" in text:
        raise argparse.ArgumentTypeError(
            f"'{text}' is not an IPv4 address or a host name without a port. IPv6 is not supported."
        )
    return text


def client_name(text: str) -> str:
    """Only plain names, because the page and MCP read a pattern in different ways."""
    if not HOST_NAME.fullmatch(address(text)):
        raise argparse.ArgumentTypeError(f"'{text}' is not a host name or an IPv4 address.")
    return text


def serve_http(
    store: Store, host: str, port: int, *, with_page: bool, client_names: Sequence[str]
) -> None:
    from flowforge import http  # the stdio servers start faster without it

    always_use_tokens = read_confirm()
    store.initialize()
    tokens = read_tokens(store)
    try:
        app = App(store, tokens, always_use_tokens=always_use_tokens)
        http.serve(app, host, port, with_page=with_page, client_names=client_names)
    except OSError as error:
        sys.exit(f"flowforge: {host} port {port} cannot be used: {error.strerror}.")


def read_confirm() -> bool:
    confirm = os.environ.get("FLOWFORGE_CONFIRM")
    if confirm not in (None, "", "token"):
        sys.exit(f"flowforge: FLOWFORGE_CONFIRM is '{confirm}', but it can only be 'token'.")
    return confirm == "token"


def find_principal(store: Store, user_id: UserId) -> Principal:
    with store.read() as tx:
        directory = load_directory(tx)
    if user_id not in directory.users:
        known = ", ".join(sorted(directory.users))
        sys.exit(f"flowforge: FLOWFORGE_USER is '{user_id}', but the users are: {known}.")
    return directory.principal(user_id)


if __name__ == "__main__":
    main()
