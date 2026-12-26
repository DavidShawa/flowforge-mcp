"""Kills delivery workers in the middle of their work: python -m bench.outbox [--url postgresql://...]

A real serve-http takes the requests, and two real workers tell a receiver on 127.0.0.1 of them.
The receiver kills a worker with SIGKILL now and then: before it answers, so that the worker never
learns that the message arrived, or right after it. Each worker is started again. In the end, every
committed notification must have arrived, and a rehearsal or a dry run must have sent nothing.

It takes more than a minute, because what a killed worker had claimed is only free again after 60
seconds.

It uses a new SQLite file, which it deletes. With --url it resets that PostgreSQL database instead
and leaves the rows there, so nobody else may need that one.
"""

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from typing import Any

import anyio
from sqlalchemy import URL, func, select

from bench.callers import Caller, Server, callers, serving
from bench.dataset import (
    Dataset,
    database_url,
    deleted_afterwards,
    new_dataset,
    refusals_as_exit,
)
from flowforge.core.directory import UserId
from flowforge.examples import load_example
from flowforge.store import Store, begin_to_use_outbox, database_name, undelivered
from flowforge.store.schema import notifications, outbox

NOTIFICATIONS, ONLY_REHEARSED, KILLS = 600, 100, 10
WORKERS = ("first", "second")
DRIVERS = 8
PURCHASE = "purchase_approval"
FORM = {"item": "Oscilloscope", "amount": 100}  # the approval of the manager is the only one
NO_WEBHOOK = {"FLOWFORGE_WEBHOOK_URL": "", "FLOWFORGE_WEBHOOK_SECRET": ""}


@dataclass
class Workers:
    """Two processes. Each has an address of its own, so the receiver knows whom to kill."""

    dataset: Dataset
    database: Mapping[str, str]  # the environment variables that name it
    address: str
    running: dict[str, subprocess.Popen[bytes]] = field(default_factory=dict)

    def start(self, name: str) -> None:
        env = {
            **self.database,
            "FLOWFORGE_WEBHOOK_URL": f"{self.address}/{name}",
            "FLOWFORGE_WEBHOOK_SECRET": secrets.token_urlsafe(16),
        }
        with (self.dataset.directory / f"{name}.log").open("ab") as log:
            self.running[name] = subprocess.Popen(
                [sys.executable, "-m", "flowforge", "worker"],
                env=os.environ | env,
                stdout=log,
                stderr=log,
            )

    def kill(self, name: str) -> None:
        self.running[name].kill()
        self.running[name].wait()

    def stop(self) -> None:
        for process in self.running.values():
            process.terminate()
        for process in self.running.values():
            process.wait(20)


class Receiver:
    def __init__(
        self, dataset: Dataset, database: Mapping[str, str], kill_at: Sequence[int]
    ) -> None:
        self.got: list[tuple[str, bytes]] = []  # the key and the body
        self.killed_before_the_answer: list[str] = []
        self.killed_after_the_answer: list[str] = []
        lock = Lock()
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                name = self.path.strip("/")
                key = self.headers["Idempotency-Key"]
                body = self.rfile.read(int(self.headers["Content-Length"]))
                with lock:
                    receiver.got.append((key, body))
                    number = len(receiver.got)
                if number not in kill_at:
                    self.answer()
                elif kill_at.index(number) % 2:
                    self.answer()
                    receiver.workers.kill(name)
                    receiver.killed_after_the_answer.append(key)
                    receiver.workers.start(name)
                else:
                    receiver.workers.kill(name)
                    receiver.killed_before_the_answer.append(key)
                    receiver.workers.start(name)

            def answer(self) -> None:
                self.send_response(204)
                self.end_headers()
                self.wfile.flush()

            def log_message(self, *_: Any) -> None:
                pass

        self.site = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.workers = Workers(dataset, database, f"http://127.0.0.1:{self.site.server_port}")


@contextmanager
def receiving(
    dataset: Dataset, database: Mapping[str, str], kill_at: Sequence[int]
) -> Iterator[Receiver]:
    receiver = Receiver(dataset, database, kill_at)
    thread = Thread(target=receiver.site.serve_forever)
    thread.start()
    try:
        for name in WORKERS:
            receiver.workers.start(name)
        yield receiver
    finally:
        receiver.workers.stop()
        receiver.site.shutdown()
        thread.join()
        receiver.site.server_close()


async def _done(caller: Caller, tool: str, **arguments: Any) -> Any:
    reply = await caller(tool, **arguments)
    if not reply.ok:
        raise RuntimeError(f"{tool} answered {reply}")
    return reply.data


async def _rehearsed(caller: Caller, tool: str, **arguments: Any) -> str:
    """Leaves the server after the transaction that it rolls back, with the token to go on."""
    reply = await caller(tool, **arguments)
    if reply.code != "CONFIRMATION_REQUIRED":
        raise RuntimeError(f"{tool} answered {reply} instead of asking for a confirmation")
    return str(reply.details["confirmation_token"])


async def drive(server: Server, dataset: Dataset, confirmed: int, only_rehearsed: int) -> set[str]:
    """Returns the requests whose approval was rehearsed and never confirmed."""
    left: set[str] = set()
    places = iter(range(confirmed + only_rehearsed))
    everyone = [UserId("alice"), *[UserId("dana")] * DRIVERS, *[UserId("maya")] * DRIVERS]
    async with callers(dataset, server, everyone, agrees=False) as (admin, *people):
        await _done(admin, "create_process", definition=load_example(PURCHASE))
        token = await _rehearsed(admin, "publish_process", process_key=PURCHASE)
        await _done(admin, "publish_process", process_key=PURCHASE, confirmation_token=token)

        async def one(applicant: Caller, manager: Caller) -> None:
            for place in places:
                started = await _done(
                    applicant, "start_process_instance", process_key=PURCHASE, form=FORM
                )
                [task] = started["tasks"]
                asked = {"task_id": task["task_id"]}
                token = await _rehearsed(manager, "approve_request", **asked)
                if place >= confirmed:
                    await _done(applicant, "simulate_request", process_key=PURCHASE, form=FORM)
                    left.add(started["instance_id"])
                else:
                    await _done(manager, "approve_request", **asked, confirmation_token=token)

        async with anyio.create_task_group() as group:
            for applicant, manager in zip(people[:DRIVERS], people[DRIVERS:], strict=True):
                group.start_soon(one, applicant, manager)
    return left


def wait_until_told(store: Store, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with store.read() as tx:
            _, failed, waiting = undelivered(tx, 0)
        if not failed + waiting:
            return
        time.sleep(0.25)


def outbox_report(
    dataset: Dataset, url: URL | None, confirmed: int, only_rehearsed: int, kills: int
) -> Any:
    if url is None:
        store = dataset.store()
        store.initialize()
        database = {"FLOWFORGE_DB": str(dataset.database), "FLOWFORGE_DATABASE_URL": ""}
    else:
        store = Store(url)
        store.reset()
        database = {"FLOWFORGE_DATABASE_URL": url.render_as_string(hide_password=False)}
    # The first worker does this, but it can start later than the server.
    with store.write() as tx:
        begin_to_use_outbox(tx)
    # In the first sixth, so that the claims of the dead run out while the rest is still sent.
    kill_at = [confirmed * (number + 1) // (kills * 6) for number in range(kills)]
    began = time.perf_counter()
    with receiving(dataset, database, kill_at) as receiver:
        with serving(dataset, ["alice", "dana", "maya"], **database, **NO_WEBHOOK) as server:
            left = anyio.run(drive, server, dataset, confirmed, only_rehearsed)
            driven = time.perf_counter() - began
            wait_until_told(store, 120)
    with store.read() as tx:
        committed = tx.scalars(select(func.count()).select_from(notifications)).one()
        told = Counter(tx.scalars(select(notifications.c.instance_id)))
        rows = set(tx.scalars(select(outbox.c.id)))
        _, failed, waiting = undelivered(tx, 0)
        name = database_name(tx)

    bodies: defaultdict[str, set[bytes]] = defaultdict(set)
    for key, body in receiver.got:
        bodies[key].add(body)
    arrivals = Counter(key for key, _ in receiver.got)
    repeated = {key for key, times in arrivals.items() if times > 1}
    killed = {*receiver.killed_before_the_answer, *receiver.killed_after_the_answer}
    # What a receiver knows that drops every key it has seen before.
    kept = Counter(json.loads(next(iter(found)))["instance_id"] for found in bodies.values())
    checks = {
        "every_committed_notification_arrived": kept == told and committed == confirmed,
        "every_message_has_a_row": arrivals.keys() == rows,
        "a_repeat_has_the_same_body": all(len(found) == 1 for found in bodies.values()),
        "only_what_a_killed_worker_sent_was_repeated": repeated <= killed,
        "nothing_was_sent_for_a_rehearsal": len(left) == only_rehearsed and not left & kept.keys(),
        "every_kill_happened": len(killed) == kills,
        "nothing_failed_or_waits": failed == waiting == 0,
    }
    return {
        "database": name,
        "committed_notifications": committed,
        "messages_received": len(receiver.got),
        "different_keys": len(arrivals),
        "arrived_twice": sum(times == 2 for times in arrivals.values()),
        "arrived_more_often": sum(times > 2 for times in arrivals.values()),
        "killed_before_the_answer": len(receiver.killed_before_the_answer),
        "of_those_repeated": len(repeated & {*receiver.killed_before_the_answer}),
        "killed_after_the_answer": len(receiver.killed_after_the_answer),
        "of_these_repeated": len(repeated & {*receiver.killed_after_the_answer}),
        "approvals_only_rehearsed": len(left),
        "dry_runs": len(left),
        "seconds_until_the_last_call": round(driven, 1),
        "seconds": round(time.perf_counter() - began, 1),
        "checks": checks,
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.outbox", description=__doc__)
    parser.add_argument("--notifications", type=int, default=NOTIFICATIONS)
    parser.add_argument("--only-rehearsed", type=int, default=ONLY_REHEARSED)
    parser.add_argument("--kills", type=int, default=KILLS)
    parser.add_argument("--url", type=database_url, help="of a PostgreSQL database that is reset")
    options = parser.parse_args()
    with refusals_as_exit(), deleted_afterwards(new_dataset(None), False) as dataset:
        report = outbox_report(
            dataset, options.url, options.notifications, options.only_rehearsed, options.kills
        )
    print(json.dumps(report, indent=2))
    if not all(report["checks"].values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
