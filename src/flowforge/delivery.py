"""Tells an outside system what the outbox has. Its address and the secret come only from the
environment of whoever runs this, and without them nothing connects to anything."""

import hashlib
import hmac
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from io import BufferedReader, RawIOBase
from socket import socket
from threading import Event, Thread
from typing import Any, cast
from urllib.parse import SplitResult, urlsplit

from flowforge.store import (
    Delivery,
    Store,
    StoreBusy,
    Tx,
    begin_to_use_outbox,
    claim_delivery,
    mark_delivered,
    mark_failed,
)

logger = logging.getLogger(__name__)

SECONDS_TO_ANSWER = 5.0  # for all of it: the name, the connection, TLS, the message, the answer
MAX_ANSWER_BYTES = 64 * 1024  # of the head of an answer. Its body is not read
SECONDS_TO_FINISH = (
    2.0  # what a worker that is told to stop still has for the message it is sending
)
CLAIM = timedelta(seconds=60)  # much longer than one try takes, or two workers could send one row
WAITS = (  # after each failure but the last one
    timedelta(seconds=10),
    timedelta(minutes=1),
    timedelta(minutes=10),
    timedelta(hours=1),
)
SECONDS_BETWEEN_LOOKS = 1.0

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Receiver:
    # Not in the repr, because the path of a webhook is often a secret too.
    url: SplitResult = field(repr=False)
    secret: bytes = field(repr=False)

    @property
    def origin(self) -> str:
        """The part of the address that can be shown."""
        return f"{self.url.scheme}://{self.url.netloc}"


def read_receiver() -> Receiver | None:
    """From FLOWFORGE_WEBHOOK_URL and FLOWFORGE_WEBHOOK_SECRET, or None when neither is set.

    Complaints repeat neither of them, because each can be a secret.
    """
    address = os.environ.get("FLOWFORGE_WEBHOOK_URL", "").strip()
    secret = os.environ.get("FLOWFORGE_WEBHOOK_SECRET", "").strip()
    if not address and not secret:
        return None
    if not address or not secret:
        sys.exit(
            "flowforge: set both FLOWFORGE_WEBHOOK_URL and FLOWFORGE_WEBHOOK_SECRET, or neither."
        )
    try:
        url = urlsplit(address)
        fits = url.scheme in ("http", "https") and url.hostname and url.port != 0
    except ValueError:
        fits = False
    is_plain = address.isascii() and address.isprintable() and " " not in address
    if not fits or not is_plain or "@" in url.netloc or url.fragment:
        sys.exit(
            "flowforge: FLOWFORGE_WEBHOOK_URL is not an http or https address without a user "
            "name and a fragment, such as https://hooks.example/flowforge."
        )
    return Receiver(url, os.fsencode(secret))


def deliver_next(store: Store, receiver: Receiver, now: Clock = _utc_now) -> bool:
    """Sends the row that has been due for the longest. False when none is due.

    The claim is committed before anything is sent, and the result after it. A crash in between
    leaves the row claimed, and it is sent again when the claim runs out.
    """
    with store.write() as tx:
        delivery = claim_delivery(tx, now(), now() + CLAIM)
    if delivery is None:
        return False
    error = _post(receiver, delivery)
    if error is None:
        _record(store, delivery, now, lambda tx: mark_delivered(tx, delivery.id, now()))
        return True
    waits = WAITS[delivery.failures : delivery.failures + 1]
    next_try_at = now() + waits[0] if waits else None
    _record(store, delivery, now, lambda tx: mark_failed(tx, delivery, error, next_try_at))
    logger.warning(
        "Delivery %s of %s failed: %s. %s",
        delivery.id,
        delivery.instance_id,
        error,
        f"Next try at {next_try_at:%Y-%m-%d %H:%M:%SZ}."
        if next_try_at
        else f"It is not tried again. To send it again: flowforge resend {delivery.id}",
    )
    return True


def _record(store: Store, delivery: Delivery, now: Clock, write: Callable[[Tx], None]) -> None:
    """Tries for as long as the claim lasts, because a result that is lost means a second send."""
    while True:
        try:
            with store.write() as tx:
                return write(tx)
        except StoreBusy:
            if now() >= delivery.claimed_until:
                raise


def _post(receiver: Receiver, delivery: Delivery) -> str | None:
    """None when the receiver has accepted it, or else what went wrong.

    This follows no redirect, so the receiver cannot send the server to another address.
    """
    body = json.dumps(
        {
            "event_id": delivery.id,
            "instance_id": delivery.instance_id,
            "node_id": delivery.node_id,
            "recipient_ids": delivery.recipient_ids,
        }
    ).encode()
    signature = hmac.new(receiver.secret, body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "Idempotency-Key": delivery.id,
        "X-Flowforge-Signature": f"sha256={signature}",
    }
    url = receiver.url
    connect = HTTPSConnection if url.scheme == "https" else HTTPConnection
    target = (url.path or "/") + (f"?{url.query}" if url.query else "")
    deadline = time.monotonic() + SECONDS_TO_ANSWER

    def exchange() -> int:
        with closing(connect(url.hostname or "", url.port, timeout=SECONDS_TO_ANSWER)) as conn:
            conn.connect()
            conn.sock.settimeout(_left_until(deadline))
            conn.request("POST", target, body, headers)
            answer = HTTPResponse(cast(socket, _Answer(conn.sock, deadline)), method="POST")
            answer.begin()
            return answer.status

    try:
        status = _within(SECONDS_TO_ANSWER, exchange)
    except TimeoutError:
        return f"no complete answer within {SECONDS_TO_ANSWER:g} seconds"
    except OSError as error:
        return str(error) or type(error).__name__
    except HTTPException as error:
        return type(error).__name__  # its text can be anything that the receiver sent
    return None if 200 <= status < 300 else f"the receiver answered {status}"


def _within(seconds: float, exchange: Callable[[], int]) -> int:
    """In a thread, because nothing else ends a look-up of a name, or a connection that is tried at
    one address after the other. Whoever is late there sends nothing any more: the exchange has the
    same deadline."""
    result: Future[int] = Future()

    def run() -> None:
        try:
            result.set_result(exchange())
        except BaseException as error:
            result.set_exception(error)

    Thread(target=run, name="exchange", daemon=True).start()
    return result.result(seconds)


def _left_until(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


class _Answer(RawIOBase):
    """What the receiver sends, until the deadline and up to MAX_ANSWER_BYTES. The timeout of a
    socket would begin again with every byte."""

    def __init__(self, sock: socket, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline
        self._bytes_left = MAX_ANSWER_BYTES

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        if not self._bytes_left:
            raise OSError(f"the head of the answer is longer than {MAX_ANSWER_BYTES:,} bytes")
        self._sock.settimeout(_left_until(self._deadline))
        read = self._sock.recv_into(memoryview(buffer)[: self._bytes_left])
        self._bytes_left -= read
        return read

    def makefile(self, _mode: str) -> BufferedReader:
        """For HTTPResponse, which asks a socket for this."""
        return BufferedReader(self)


@contextmanager
def delivering(store: Store, receiver: Receiver) -> Iterator[None]:
    """A worker in a thread. The end gives it a moment to record what it is sending, but does not
    wait for the receiver. What is not recorded is sent again when the claim runs out.

    Once this has begun, no committed notification is lost."""
    with store.write() as tx:
        begin_to_use_outbox(tx)
    stopping = Event()
    worker = Thread(target=_work, args=(store, receiver, stopping), name="delivery", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stopping.set()
        worker.join(SECONDS_TO_FINISH)
        if worker.is_alive():
            logger.warning(
                "Stopped while a message was being sent. It is sent again in at most %d seconds.",
                CLAIM.total_seconds(),
            )


def _work(store: Store, receiver: Receiver, stopping: Event) -> None:
    while not stopping.is_set():
        try:
            if deliver_next(store, receiver):
                continue
        except StoreBusy:
            pass  # nothing was claimed, or the row is due again when its claim runs out
        except Exception:
            logger.exception("The delivery worker goes on after an error.")
        stopping.wait(SECONDS_BETWEEN_LOOKS)
