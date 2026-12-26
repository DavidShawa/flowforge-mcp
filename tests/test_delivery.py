"""An outside system hears of every notification at least once, with a key to drop a repeat by."""

import hashlib
import hmac
import json
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from typing import Any
from urllib.parse import urlsplit

import pytest
from databases import environment, execute
from office import Office
from test_cli import flowforge

from flowforge.delivery import CLAIM, Receiver, deliver_next, delivering, read_receiver
from flowforge.store import Store, claim_delivery, mark_failed, undelivered

SECRET = "fake-webhook-secret"


class Outside:
    """The outside system. It keeps what it gets, and `answer` says what it does with each."""

    def __init__(self) -> None:
        self.got: list[tuple[dict[str, str], bytes]] = []
        self.answer: Callable[[int], int] = lambda _number: 204  # the status for the nth message
        outside = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outside.got.append((dict(self.headers), body))
                self.send_response(outside.answer(len(outside.got)))
                self.send_header("Location", "/elsewhere")
                self.end_headers()

            def log_message(self, *_: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/hooks/fake-path?from=flowforge"
        self.receiver = Receiver(urlsplit(self.url), SECRET.encode())
        self.env = {"FLOWFORGE_WEBHOOK_URL": self.url, "FLOWFORGE_WEBHOOK_SECRET": SECRET}

    @property
    def keys(self) -> list[str]:
        return [headers["Idempotency-Key"] for headers, _ in self.got]

    @property
    def requests(self) -> list[str]:
        return [json.loads(body)["instance_id"] for _, body in self.got]


@pytest.fixture
def outside() -> Iterator[Outside]:
    system = Outside()
    thread = Thread(target=system.server.serve_forever, args=(0.02,))
    thread.start()
    yield system
    system.server.shutdown()
    thread.join()
    system.server.server_close()


class Clock:
    def __init__(self) -> None:
        self.time = datetime.now(UTC) + timedelta(seconds=1)

    def __call__(self) -> datetime:
        return self.time


@pytest.fixture
def clock(office: Office) -> Clock:
    """Its time moves only when a test moves it. Everything stored so far is due."""
    return Clock()


def notify(office: Office, count: int = 1) -> list[str]:
    """Below the threshold, the approval of the manager leads straight to the notification."""
    made = [office.buy(100) for _ in range(count)]
    for instance_id in made:
        office.approve("maya", instance_id)
    return made


def waiting(store: Store) -> tuple[int, int]:
    with store.read() as tx:
        _, failed, still = undelivered(tx, 0)
    return failed, still


def wait_until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline
        time.sleep(0.01)


# --- What is written, and when ---


def test_only_a_committed_change_leaves_something_to_send(office: Office) -> None:
    office.buy(100)
    office.ok("dana", "simulate_request", process_key="purchase_approval",
              form={"item": "Oscilloscope", "amount": 100})  # fmt: skip
    task_id = office.task("maya")
    asked = office.call("maya", "approve_request", tokens=True, task_id=task_id)
    assert asked["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert waiting(office.store) == (0, 0)  # the rehearsal came past the notification

    office.approve("maya")
    assert waiting(office.store) == (0, 1)


def test_a_message_has_ids_only_and_a_signature_and_its_own_key(
    office: Office, outside: Outside, clock: Clock
) -> None:
    notify(office)
    clock.time = datetime.now(UTC)
    assert deliver_next(office.store, outside.receiver, clock)
    assert not deliver_next(office.store, outside.receiver, clock)

    [(headers, body)] = outside.got
    assert json.loads(body) == {
        "event_id": headers["Idempotency-Key"],
        "instance_id": "REQ-0001",
        "node_id": "notify_office",
        "recipient_ids": ["olivia"],
    }
    signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    assert headers["X-Flowforge-Signature"] == f"sha256={signature}"
    assert waiting(office.store) == (0, 0)


# --- When a try fails, or its worker dies ---


def test_it_waits_longer_after_each_failure_and_stops_after_five(
    office: Office, outside: Outside, clock: Clock, tmp_path: Path
) -> None:
    notify(office)
    clock.time = datetime.now(UTC)
    outside.answer = lambda _: 503
    waits = []
    for _ in range(5):
        assert deliver_next(office.store, outside.receiver, clock)
        with office.store.read() as tx:
            [row], _, _ = undelivered(tx, 1)
        if row.next_try_at:
            waits.append(row.next_try_at - clock.time)
            clock.time = row.next_try_at - timedelta(microseconds=1)
            assert not deliver_next(office.store, outside.receiver, clock)
            clock.time = row.next_try_at
    assert waits == sorted(waits) and len(set(waits)) == 4
    assert row.next_try_at is None and row.failures == 5
    clock.time += timedelta(days=365)
    assert not deliver_next(office.store, outside.receiver, clock)
    assert waiting(office.store) == (1, 0)

    env = environment(office.path)
    listed = flowforge(tmp_path, "deliveries", **env).stdout
    assert listed.startswith("failed:  1\nwaiting: 0\n")
    assert row.id in listed and "failed 5 times, last: the receiver answered 503" in listed

    again = flowforge(tmp_path, "resend", row.id, **env)
    assert again.returncode == 0 and "Due again: 1." in again.stdout
    outside.answer = lambda _: 200
    clock.time = datetime.now(UTC)
    assert deliver_next(office.store, outside.receiver, clock)
    assert outside.keys == [row.id] * 6
    assert waiting(office.store) == (0, 0)


def test_resend_takes_every_failed_one_and_refuses_the_others(
    office: Office, tmp_path: Path
) -> None:
    notify(office, 3)
    execute(
        office.path, "UPDATE outbox SET next_try_at = NULL WHERE instance_id IN "
        "('REQ-0001', 'REQ-0002')",
    )  # fmt: skip
    env = environment(office.path)
    with office.store.read() as tx:
        *_, third = undelivered(tx, 9)[0]
    refused = flowforge(tmp_path, "resend", third.id, "no-such-id", **env)
    assert refused.returncode == 1 and "Due again: 0." in refused.stdout
    assert third.id in refused.stderr and "no-such-id" in refused.stderr

    assert "Due again: 2." in flowforge(tmp_path, "resend", "--all-failed", **env).stdout
    assert waiting(office.store) == (0, 3)
    assert flowforge(tmp_path, "resend", **env).returncode == 2


def test_after_a_crash_it_is_sent_again_with_the_same_key(
    office: Office, outside: Outside, clock: Clock
) -> None:
    notify(office)
    clock.time = datetime.now(UTC)

    class Dies(Store):
        """Its worker is gone as soon as the message is out."""

        writes = 0

        def write(self) -> Any:
            self.writes += 1
            if self.writes > 1:
                raise KeyboardInterrupt
            return super().write()

    with pytest.raises(KeyboardInterrupt):
        deliver_next(Dies(office.path), outside.receiver, clock)
    assert len(outside.got) == 1

    clock.time += CLAIM - timedelta(seconds=1)
    assert not deliver_next(office.store, outside.receiver, clock)  # it could still be at work
    clock.time += timedelta(seconds=1)
    assert deliver_next(office.store, outside.receiver, clock)
    [first, second] = outside.got
    assert first == second
    assert not deliver_next(office.store, outside.receiver, clock)


def test_a_failure_that_comes_too_late_does_not_undo_what_another_worker_did(
    office: Office, outside: Outside, clock: Clock
) -> None:
    notify(office)
    clock.time = datetime.now(UTC)
    with office.store.write() as tx:
        slow = claim_delivery(tx, clock.time, clock.time + CLAIM)
    assert slow
    clock.time += CLAIM
    assert deliver_next(office.store, outside.receiver, clock)
    with office.store.write() as tx:
        mark_failed(tx, slow, "timed out", clock.time)
    assert waiting(office.store) == (0, 0)


def test_two_workers_send_each_row_once(office: Office, outside: Outside) -> None:
    made = notify(office, 12)
    other = Store(office.path)  # as in another process: it does not take turns with the first
    with delivering(office.store, outside.receiver), delivering(other, outside.receiver):
        wait_until(lambda: waiting(office.store) == (0, 0))
    assert Counter(outside.requests) == Counter(made)


def test_a_result_is_kept_when_the_database_is_busy_for_a_while(
    office: Office, outside: Outside
) -> None:
    notify(office)
    impatient = Store(office.path, busy_timeout=0.05)
    sent, release = Event(), Event()

    def hold() -> None:
        with office.store.write():
            sent.set()
            release.wait(5)

    holder = Thread(target=hold)

    def answer(_: int) -> int:
        holder.start()
        assert sent.wait(5)
        Thread(target=lambda: (time.sleep(0.3), release.set())).start()
        return 200

    outside.answer = answer
    assert deliver_next(impatient, outside.receiver)
    holder.join()
    assert waiting(office.store) == (0, 0)


# --- Where it is sent ---


def test_a_redirect_is_a_failure_and_is_not_followed(
    office: Office, outside: Outside, clock: Clock
) -> None:
    notify(office)
    clock.time = datetime.now(UTC)
    outside.answer = lambda _: 307
    assert deliver_next(office.store, outside.receiver, clock)
    assert len(outside.got) == 1
    with office.store.read() as tx:
        [row], _, _ = undelivered(tx, 1)
    assert row.last_error == "the receiver answered 307"


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://private.example/",
        "private.example/hook",
        "https://",
        "https://user:private@hooks.example/",
        "https://hooks.example:private/",
        "https://hooks.example/a private",
        "https://hooks.example/private\u00e9",
        "https://hooks.example/#private",
        "https://[private/",
    ],
)
def test_an_address_that_is_not_plain_http_is_refused_and_not_repeated(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("FLOWFORGE_WEBHOOK_URL", url)
    monkeypatch.setenv("FLOWFORGE_WEBHOOK_SECRET", SECRET)
    with pytest.raises(SystemExit) as refused:
        read_receiver()
    assert "http or https" in str(refused.value)
    assert "private" not in str(refused.value) and SECRET not in str(refused.value)


@pytest.mark.parametrize("command", ["worker", "serve-http"])
@pytest.mark.parametrize("name", ["FLOWFORGE_WEBHOOK_URL", "FLOWFORGE_WEBHOOK_SECRET"])
def test_half_a_configuration_is_refused(tmp_path: Path, command: str, name: str) -> None:
    result = flowforge(tmp_path, command, **{name: "https://private.example"})
    assert result.returncode == 1 and "or neither" in result.stderr
    assert "private" not in result.stdout + result.stderr


def test_without_a_configuration_there_is_no_receiver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("FLOWFORGE_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("FLOWFORGE_WEBHOOK_SECRET", raising=False)
    assert read_receiver() is None
    result = flowforge(tmp_path, "worker")
    assert result.returncode == 1 and "FLOWFORGE_WEBHOOK_URL" in result.stderr


# --- Real processes ---


@contextmanager
def running(office: Office, outside: Outside, *command: str) -> Iterator[subprocess.Popen[str]]:
    process = subprocess.Popen(
        [sys.executable, "-m", "flowforge", *command],
        env=os.environ | outside.env | environment(office.path),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        yield process
    finally:
        process.kill()
        process.wait()


COMMANDS = pytest.mark.parametrize("command", [("worker",), ("serve-http", "--port", "0")], ids=len)


@COMMANDS
def test_a_stopped_process_first_records_what_it_is_sending(
    office: Office, outside: Outside, command: tuple[str, ...]
) -> None:
    notify(office, 2)
    arrived = Event()

    def slow(_: int) -> int:
        arrived.set()
        time.sleep(0.5)
        return 200

    outside.answer = slow
    with running(office, outside, *command) as process:
        assert arrived.wait(20)
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=15)
    assert len(outside.got) == 1
    assert waiting(office.store) == (0, 1)
    assert f"to http://127.0.0.1:{outside.server.server_port}." in output
    assert SECRET not in output and "fake-path" not in output


@COMMANDS
def test_a_failure_is_logged_without_the_secret(
    office: Office, outside: Outside, command: tuple[str, ...]
) -> None:
    notify(office)
    outside.answer = lambda _: 500
    with running(office, outside, *command) as process:
        assert process.stdout is not None
        seen = ""
        while "the receiver answered 500" not in seen:
            line = process.stdout.readline()
            assert line, seen
            seen += line
    assert SECRET not in seen and "fake-path" not in seen
