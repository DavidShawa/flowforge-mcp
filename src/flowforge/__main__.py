import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from flowforge.core.directory import Principal, UserId
from flowforge.server import App, build_server
from flowforge.store import Store, load_directory


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="flowforge",
        description="Demo MCP server: an agent builds approval workflows, then runs them.",
        epilog="FLOWFORGE_DB names the SQLite file. The default is flowforge.db in this directory. "
        "FLOWFORGE_CONFIRM=token makes serve confirm with tokens, whatever the client supports.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="serve MCP over stdio for the user named by FLOWFORGE_USER")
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


def serve(store: Store) -> None:
    user_id = os.environ.get("FLOWFORGE_USER")
    if not user_id:
        sys.exit("flowforge: set FLOWFORGE_USER to the id of the user to act for.")
    confirm = os.environ.get("FLOWFORGE_CONFIRM")
    if confirm not in (None, "", "token"):
        sys.exit(f"flowforge: FLOWFORGE_CONFIRM is '{confirm}', but it can only be 'token'.")
    store.initialize()
    principal = find_principal(store, UserId(user_id))
    build_server(App(store, principal, always_use_tokens=confirm == "token")).run("stdio")


def find_principal(store: Store, user_id: UserId) -> Principal:
    with store.read() as tx:
        users = load_directory(tx).users
    user = users.get(user_id)
    if user is None:
        known = ", ".join(sorted(users))
        sys.exit(f"flowforge: FLOWFORGE_USER is '{user_id}', but the users are: {known}.")
    return Principal(user.id, user.roles, user.department_id)


if __name__ == "__main__":
    main()
