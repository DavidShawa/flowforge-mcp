import argparse
import os
import re
import signal
import sys
import time
from collections import Counter
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from getpass import getpass
from importlib.util import find_spec
from pathlib import Path
from random import sample
from urllib.parse import urlsplit

from sqlalchemy import URL, make_url
from sqlalchemy.exc import ArgumentError, DatabaseError, OperationalError

from flowforge.calls import App
from flowforge.core.directory import Principal, UserId
from flowforge.delivery import delivering, read_receiver
from flowforge.identity import read_tokens
from flowforge.server import build_server
from flowforge.signin import UnfitPassword, set_password
from flowforge.store import (
    POSTGRES_DRIVER,
    NotCopied,
    SignInEvent,
    SignInEventName,
    Store,
    StoreBusy,
    Undelivered,
    Verdict,
    all_instances,
    copy_all,
    discard_undelivered,
    is_outbox_used,
    load_directory,
    newest_sign_in_events,
    send_again,
    shown_address,
    undelivered,
    verify_instances,
)

HOST_NAME = re.compile(r"[A-Za-z0-9._-]+")
DEFAULT_PORTS = {"http": 80, "https": 443}
VERIFIED_AT_ONCE = 500  # requests, which bounds the memory
MAX_MISMATCHES = 20
WHAT_HAPPENED: dict[SignInEventName, str] = {
    "signed_in": "signed in",
    "failed": "sign-in failed",
    "signed_out": "signed out",
    "reused": "ended: a code or refresh token was used twice",
    "password_changed": "ended: new password",
}


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="flowforge",
        description="Demo MCP server: an agent builds approval workflows, then runs them.",
        epilog="FLOWFORGE_DB names the SQLite file. The default is flowforge.db in this directory. "
        "FLOWFORGE_DATABASE_URL names a PostgreSQL database to use instead, as "
        "postgresql+psycopg://USER:PASSWORD@HOST/DATABASE. "
        "FLOWFORGE_CONFIRM=token makes the MCP servers confirm with tokens, whatever the client "
        "supports. FLOWFORGE_TOKENS gives serve-http fixed bearer tokens for scripts, besides "
        "sign-in, as alice=TOKEN,dana=TOKEN. FLOWFORGE_WEBHOOK_URL and FLOWFORGE_WEBHOOK_SECRET "
        "name the outside system that worker and serve-http tell of notifications.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="serve MCP over stdio for the user named by FLOWFORGE_USER")
    http = commands.add_parser(
        "serve-http",
        help="serve MCP over HTTP for everyone who signs in, with the live page and REST",
    )
    http.add_argument("--port", type=int, default=8322, help="the default is %(default)s")
    http.add_argument(
        "--host",
        default="127.0.0.1",
        type=address,
        help="the IPv4 address to listen on, by default %(default)s. On an address that other "
        "machines can reach, the page and REST are off, unless you add --with-page",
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
        "server. Repeat it for more. localhost, 127.0.0.1 and --host always work. The demo "
        "password is then refused",
    )
    http.add_argument(
        "--public-url",
        type=public_origin,
        metavar="URL",
        help="how clients reach this server when a proxy with TLS is in front of it, such as "
        "https://flow.example. Without it, people can sign in only from this machine",
    )
    http.add_argument(
        "--demo-passwords",
        action="store_true",
        help="accept the public demo password although others can reach this server. Then anyone "
        "who reaches it can sign in as any user without a password of their own",
    )
    watch = commands.add_parser("watch", help="show every change live on a local web page")
    watch.add_argument("--port", type=int, default=8321, help="the default is %(default)s")
    password = commands.add_parser(
        "set-password",
        help="give a user a password for serve-http, and end their sign-ins. Asks for it, or "
        "reads one line from a pipe",
    )
    password.add_argument("user", metavar="USER", help="the id of the user, such as dana")
    events = commands.add_parser("sign-ins", help="list who signed in and out, newest first")
    events.add_argument(
        "--limit", type=int, default=50, help="how many to list, by default %(default)s"
    )
    verify_ = commands.add_parser(
        "verify",
        help="replay every request from the audit log and compare it with what is stored. "
        "Changes nothing. The exit status is 1 when one does not match",
    )
    verify_.add_argument(
        "--sample",
        type=at_least_one,
        metavar="N",
        help="replay only N requests, picked at random",
    )
    commands.add_parser(
        "worker",
        help="tell the system at FLOWFORGE_WEBHOOK_URL of every notification, until stopped. "
        "serve-http does the same while it runs, when that is set",
    )
    deliveries = commands.add_parser(
        "deliveries",
        help="list what the outside system has not been told yet, failed deliveries first",
    )
    deliveries.add_argument(
        "--limit", type=int, default=50, help="how many to list, by default %(default)s"
    )
    resend_ = commands.add_parser(
        "resend", help="send failed deliveries again, with five new tries each"
    )
    which = resend_.add_mutually_exclusive_group(required=True)
    which.add_argument("--all-failed", action="store_true", help="every one that has failed")
    which.add_argument("ids", nargs="*", default=[], metavar="ID", help="as deliveries lists it")
    commands.add_parser(
        "discard-deliveries",
        help="delete every message to the outside system that has failed or still waits, so that "
        "no worker sends it. The requests and their notifications stay",
    )
    commands.add_parser(
        "reset",
        help="delete all processes, requests, passwords and sign-ins, keep the seed users",
    )
    copying = commands.add_parser(
        "copy-to-postgres",
        help="copy everything from an SQLite file into an empty PostgreSQL database, and verify "
        "the copy. Changes nothing in the file. Stop its servers first, because what they write "
        "later is not copied",
    )
    copying.add_argument(
        "--from", dest="source", required=True, type=Path, metavar="FILE", help="the SQLite file"
    )
    copying.add_argument(
        "--to",
        dest="target",
        metavar="URL",
        help="the database, by default the one that FLOWFORGE_DATABASE_URL names. Other users of "
        "this machine can see a password that is typed here",
    )
    arguments = parser.parse_args(argv)
    if arguments.command == "copy-to-postgres":
        copy_to_postgres(arguments.source, arguments.target)
        return

    location = read_location()
    store = Store(location)
    try:
        run(arguments, location, store)
    except OperationalError as error:
        if isinstance(location, Path):
            raise
        sys.exit(f"flowforge: {store.name} cannot be used: {error.orig}")
    except StoreBusy as error:
        reason = f": {error.__cause__}" if error.__cause__ else ""
        sys.exit(f"flowforge: {store.name} is busy, so try again shortly{reason}")


def read_location() -> Path | URL:
    written = os.environ.get("FLOWFORGE_DATABASE_URL")
    if not written:
        return Path(os.environ.get("FLOWFORGE_DB") or "flowforge.db")
    return postgres_url(
        written, "FLOWFORGE_DATABASE_URL", "For an SQLite file, set FLOWFORGE_DB instead."
    )


# Nobody can read such a URL in two ways. With a "@", "/", "?" or "#" that is not escaped, half of a
# password can look like the host or the database, and it would be shown as that.
POSTGRES_URL = re.compile(
    r"postgresql(\+psycopg)?://"
    r"([^\s@/?#:]*(:[^\s@/?#]*)?@)?"  # user and password
    r"(\[[0-9A-Fa-f:.]+\]|[\w.-]*)(:[0-9]+)?"
    r"/[^\s@/?#]*"
    r"(\?[^\s@?#]*)?"
)


def postgres_url(written: str, source: str, otherwise: str = "") -> URL:
    """Complaints never repeat the URL, because it has a password in it."""
    try:
        if not POSTGRES_URL.fullmatch(written):
            raise ValueError
        url = make_url(written).set(drivername=POSTGRES_DRIVER)
        shown_address(url)
    except (ArgumentError, ValueError):
        sys.exit(
            f"flowforge: {source} is not the URL of a PostgreSQL database, such as "
            f"{POSTGRES_DRIVER}://USER:PASSWORD@HOST/DATABASE. It needs one plain host and one "
            "plain database name. In a password, write @ as %40, / as %2F, ? as %3F and # as %23. "
            f"{otherwise}".rstrip()
        )
    if not find_spec("psycopg"):
        sys.exit(
            f"flowforge: {source} needs the driver of PostgreSQL. Install flowforge "
            "with the extra 'postgres', such as with: uv sync --extra postgres"
        )
    return url


def run(arguments: argparse.Namespace, location: Path | URL, store: Store) -> None:
    match arguments.command:
        case "reset":
            store.reset()
            print(f"Reset {store.name}.")
        case "set-password":
            store.initialize()
            change_password(store, arguments.user)
        case "sign-ins":
            store.initialize()
            with store.read() as tx:
                for event in newest_sign_in_events(tx, max(arguments.limit, 0)):
                    print(sign_in_line(event))
        case "worker":
            work(store)
        case "deliveries":
            store.initialize()
            list_deliveries(store, max(arguments.limit, 0))
        case "resend":
            store.initialize()
            resend(store, None if arguments.all_failed else set(arguments.ids))
        case "discard-deliveries":
            store.initialize()
            with store.write() as tx:
                discarded = discard_undelivered(tx)
            print(f"Discarded: {discarded:,}.")
        case "verify":
            verify(location, arguments.sample)
        case "watch":
            from flowforge import web  # the MCP servers start faster without it

            store.initialize()
            print(f"Watching {store.name}.")
            try:
                web.serve(store, arguments.port)
            except OSError as error:
                sys.exit(f"flowforge: port {arguments.port} cannot be used: {error.strerror}.")
        case "serve":
            serve(store)
        case "serve-http":
            print(f"Serving {store.name}.")
            serve_http(
                store,
                arguments.host,
                arguments.port,
                with_page=arguments.with_page,
                client_names=arguments.allow_host,
                public_url=arguments.public_url,
                demo_passwords=arguments.demo_passwords,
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


def public_origin(text: str) -> str:
    """Written as browsers and clients write it, because OAuth compares it as text."""
    parts = urlsplit(text)
    try:
        host, port = parts.hostname or "", parts.port
    except ValueError:
        host, port = "", None
    is_safe = parts.scheme == "https" or (
        parts.scheme == "http" and host in ("localhost", "127.0.0.1")
    )
    is_bare = parts.path in ("", "/") and not (parts.query or parts.fragment or "@" in parts.netloc)
    if not (is_safe and is_bare and HOST_NAME.fullmatch(host)):
        raise argparse.ArgumentTypeError(
            f"'{text}' is not an https address without a path, such as https://flow.example. "
            "http works only for localhost and 127.0.0.1."
        )
    end = "" if port in (None, DEFAULT_PORTS[parts.scheme]) else f":{port}"
    return f"{parts.scheme}://{host}{end}"


def serve_http(
    store: Store,
    host: str,
    port: int,
    *,
    with_page: bool,
    client_names: Sequence[str],
    public_url: str | None,
    demo_passwords: bool,
) -> None:
    from flowforge import http  # the stdio servers start faster without it

    always_use_tokens = read_confirm()
    store.initialize()
    tokens = read_tokens(store)
    receiver = read_receiver()
    if receiver:
        print(f"Notifications are sent to {receiver.origin}.", flush=True)
        # uvicorn repeats the signal once it has stopped. By default that would end the process
        # before the worker has recorded what it is sending.
        signal.signal(signal.SIGTERM, lambda number, _: sys.exit(128 + number))
    try:
        with delivering(store, receiver) if receiver else nullcontext():
            http.serve(
                store,
                host,
                port,
                fixed_tokens=tokens,
                public_url=public_url,
                demo_passwords=demo_passwords,
                with_page=with_page,
                client_names=client_names,
                always_use_tokens=always_use_tokens,
            )
    except OSError as error:
        sys.exit(f"flowforge: {host} port {port} cannot be used: {error.strerror}.")


def read_confirm() -> bool:
    confirm = os.environ.get("FLOWFORGE_CONFIRM")
    if confirm not in (None, "", "token"):
        sys.exit(f"flowforge: FLOWFORGE_CONFIRM is '{confirm}', but it can only be 'token'.")
    return confirm == "token"


def change_password(store: Store, name: str) -> None:
    with store.read() as tx:
        users = load_directory(tx).users
    if name not in users:
        sys.exit(f"flowforge: there is no such user. The users are: {', '.join(sorted(users))}.")
    if sys.stdin.isatty():
        password = getpass(f"New password for {name}: ")
        if getpass("The same again: ") != password:
            sys.exit("flowforge: the two passwords differ. Nothing was changed.")
    else:
        password = sys.stdin.readline().rstrip("\r\n")
    try:
        set_password(store, UserId(name), password, datetime.now(UTC))
    except UnfitPassword as error:
        sys.exit(f"flowforge: {error} Nothing was changed.")
    print(f"{name} has a new password. Every earlier sign-in of {name} has ended.")


def sign_in_line(event: SignInEvent) -> str:
    user = event.user_id or "(no such user)"
    client = event.client_name or "(no name)"
    return f"{event.at:%Y-%m-%d %H:%M:%SZ}  {user:14}  {client}  {WHAT_HAPPENED[event.event]}"


def work(store: Store) -> None:
    receiver = read_receiver()
    if receiver is None:
        sys.exit(
            "flowforge: there is nobody to tell. Set FLOWFORGE_WEBHOOK_URL to the address of the "
            "outside system and FLOWFORGE_WEBHOOK_SECRET to the secret that signs each message."
        )
    store.initialize()
    # Blocked before the worker begins, so that they end the wait below and not the worker.
    ends = {signal.SIGINT, signal.SIGTERM}
    signal.pthread_sigmask(signal.SIG_BLOCK, ends)
    with delivering(store, receiver):
        print(f"Sending the notifications in {store.name} to {receiver.origin}.", flush=True)
        signal.sigwait(ends)


def list_deliveries(store: Store, limit: int) -> None:
    with store.read() as tx:
        found, failed, waiting = undelivered(tx, limit)
        is_used = is_outbox_used(tx)
    if not is_used:
        print("No worker has had an outside system to tell yet, so no message was stored.")
    print(f"failed:  {failed:,}\nwaiting: {waiting:,}")
    for delivery in found:
        print(delivery_line(delivery))


def delivery_line(delivery: Undelivered) -> str:
    line = (
        f"{delivery.id}  {delivery.created_at:%Y-%m-%d %H:%M:%SZ}  {delivery.instance_id}  "
        f"{delivery.node_id}  "
    )
    if delivery.next_try_at is None:
        return f"{line}failed {delivery.failures} times, last: {delivery.last_error}"
    line += f"waiting, due {delivery.next_try_at:%Y-%m-%d %H:%M:%SZ}"
    if delivery.failures:
        line += f", failed {delivery.failures} so far, last: {delivery.last_error}"
    return line


def resend(store: Store, ids: set[str] | None) -> None:
    with store.write() as tx:
        due = send_again(tx, ids, datetime.now(UTC))
    print(f"Due again: {len(due):,}. A worker or serve-http sends them.")
    if ids and (others := sorted(ids - set(due))):
        sys.exit(
            f"flowforge: not failed deliveries, so nothing was changed for: {', '.join(others)}. "
            "flowforge deliveries lists those that failed."
        )


def at_least_one(text: str) -> int:
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"'{text}' is not a whole number above 0.")
    return int(text)


def copy_to_postgres(source: Path, target: str | None) -> None:
    url = (
        postgres_url(target, "--to")
        if target
        else postgres_url(os.environ.get("FLOWFORGE_DATABASE_URL", ""), "FLOWFORGE_DATABASE_URL")
    )
    if not source.is_file():
        sys.exit(f"flowforge: there is no file {source}. --from names the SQLite file to copy.")
    copy = Store(url)
    print(f"Copying {source} to {copy.name}.", flush=True)
    began = time.perf_counter()
    try:
        copy_all(Store(source, read_only=True), copy, print_copied)
    except NotCopied as refusal:
        sys.exit(f"flowforge: {refusal} Nothing was copied.")
    except StoreBusy:
        sys.exit("flowforge: another process is using one of the databases. Nothing was copied.")
    except DatabaseError as error:
        sys.exit(f"flowforge: {error.orig}. Nothing was copied.")
    print(f"Copied in {time.perf_counter() - began:.1f} s.", flush=True)
    verify(url, None)


def print_copied(table: str, rows: int) -> None:
    print(f"{rows:>12,}  {table}", flush=True)


def verify(location: Path | URL, size: int | None) -> None:
    if isinstance(location, Path) and not location.is_file():
        sys.exit(f"flowforge: there is no file {location}. FLOWFORGE_DB names the file to verify.")
    store = Store(location, read_only=True)
    verdicts: list[Verdict] = []
    try:
        # One transaction, so that a server can go on working and every request is of one moment.
        with store.read() as tx:
            ids = all_instances(tx)
            total = len(ids)
            if size is not None and size < total:
                ids = sample(ids, size)
            began = time.perf_counter()
            for first in range(0, len(ids), VERIFIED_AT_ONCE):
                verdicts += verify_instances(tx, ids[first : first + VERIFIED_AT_ONCE])
            seconds = time.perf_counter() - began
    except DatabaseError as error:
        sys.exit(
            f"flowforge: {store.name} cannot be verified: {error.orig}. If an older version made "
            "it, start a server on it once, which adds the tables that it lacks."
        )
    print(f"Replayed {len(ids):,} of {total:,} requests in {store.name}.")
    print("\n".join(verification_lines(verdicts)))
    if verdicts:
        print(f"{len(verdicts) / seconds:,.0f} requests per second, in {seconds:.1f} s.")
    if any(verdict.result == "mismatched" for verdict in verdicts):
        sys.exit(1)


def verification_lines(verdicts: Sequence[Verdict]) -> list[str]:
    counts = Counter(verdict.result for verdict in verdicts)
    lines = [f"matched:      {counts['matched']:,}"]
    if circular := sum(v.result == "matched" and not v.form_from_log for v in verdicts):
        lines.append(
            f"  {circular:,} of them were replayed from their stored form, because the log has none"
        )
    lines.append(f"mismatched:   {counts['mismatched']:,}")
    wrong = [verdict for verdict in verdicts if verdict.result == "mismatched"]
    lines += [f"  {v.instance_id}: {'; '.join(v.reasons)}" for v in wrong[:MAX_MISMATCHES]]
    if len(wrong) > MAX_MISMATCHES:
        lines.append(f"  and {len(wrong) - MAX_MISMATCHES:,} more")
    lines.append(f"unverifiable: {counts['unverifiable']:,}")
    unclear = [verdict for verdict in verdicts if verdict.result == "unverifiable"]
    for reason, count in Counter(v.reasons[0] for v in unclear).most_common():
        example = next(v.instance_id for v in unclear if v.reasons[0] == reason)
        lines.append(f"  {count:,}: {reason}, such as {example}")
    return lines


def find_principal(store: Store, user_id: UserId) -> Principal:
    with store.read() as tx:
        directory = load_directory(tx)
    if user_id not in directory.users:
        known = ", ".join(sorted(directory.users))
        sys.exit(f"flowforge: FLOWFORGE_USER is '{user_id}', but the users are: {known}.")
    return directory.principal(user_id)


if __name__ == "__main__":
    main()
