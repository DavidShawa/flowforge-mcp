"""Many people want the same thing at once: python -m bench.race --mode http

Exactly one approval, one new request and one publication may win. Everyone gets a confirmation
token first, so the race is about the calls that change something. The outcome is read back from the
database, and not only from the answers.
"""

import argparse
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import anyio
from sqlalchemy import func, insert, select

from bench.callers import Caller, Reply, Server, answer, callers, logged
from bench.dataset import Dataset, deleted_afterwards, existing_dataset, refusals_as_exit
from bench.load import Mode, serving_for
from bench.seed import add_seed_options, make_from
from bench.stats import Run, Sample, summary
from flowforge.core.directory import DepartmentId, Role, User, UserId
from flowforge.examples import load_example
from flowforge.store import Store, load_directory
from flowforge.store.schema import (
    audit_log,
    idempotency_keys,
    instances,
    process_versions,
    tasks,
    users,
)

APPROVALS, STARTS, PUBLISHES = 100, 50, 16
RUNS = 5
APPLICANT, ADMIN = UserId("dana"), UserId("alice")
ANY_OF, REVISED = "race_any_of", "race_publish"
FORM = {"item": "Oscilloscope", "amount": 100}


@dataclass(frozen=True)
class Outcome:
    run: Run
    winners: int  # as the callers were told
    winners_in_database: int


def contenders(kind: str, count: int) -> list[UserId]:
    return [UserId(f"race_{kind}{number:03d}") for number in range(count)]


def prepare(store: Store) -> None:
    """The contenders, and two processes of their own. The seeded requests stay as they are."""
    people = [
        User(id_, f"Contender {id_[5:]}", DepartmentId("it"), frozenset({role}))
        for kind, count, role in (
            ("approver", APPROVALS, Role.IT),
            ("admin", PUBLISHES, Role.ADMIN),
        )
        for id_ in contenders(kind, count)
    ]
    with store.write() as tx:
        tx.execute(insert(users), [asdict(u) | {"roles": sorted(u.roles)} for u in people])
    any_of = {
        "key": ANY_OF,
        "name": "Any one of many",
        "form_fields": load_example("purchase_approval")["form_fields"],
        "nodes": [
            {"type": "startEvent", "id": "start", "name": "Submitted"},
            {
                "type": "userTask",
                "id": "review",
                "name": "Review by anyone in IT",
                "assignee": {"kind": "role", "role": "it"},
            },
            {"type": "endEvent", "id": "end", "name": "Approved"},
        ],
        "flows": [
            {"id": "to_review", "source": "start", "target": "review"},
            {"id": "to_end", "source": "review", "target": "end"},
        ],
    }
    for definition in (any_of, load_example("purchase_approval") | {"key": REVISED}):
        _set_up(store, ADMIN, "create_process", definition=definition)
        _set_up(store, ADMIN, "publish_process", process_key=definition["key"])


def _set_up(store: Store, user: UserId, tool: str, **arguments: Any) -> Any:
    with store.read() as tx:
        principal = load_directory(tx).principal(user)
    result = answer(store, principal, None, tool, arguments)
    if result.error:
        raise RuntimeError(f"{tool} failed while preparing a race: {result.error}")
    return result.data


async def _all_at_once(
    clients: Sequence[Caller], act: Callable[[int, Caller], Awaitable[Reply]]
) -> tuple[Run, list[Reply]]:
    samples: list[Sample] = []
    replies: list[Reply] = []
    go = anyio.Event()

    async def one(place: int, caller: Caller) -> None:
        await go.wait()
        began = time.perf_counter()
        reply = await act(place, caller)
        seconds = time.perf_counter() - began
        samples.append(Sample("race", seconds, reply.code, reply.answer_bytes, reply.result_bytes))
        replies.append(reply)

    async with anyio.create_task_group() as group:
        for place, caller in enumerate(clients):
            group.start_soon(one, place, caller)
        await anyio.wait_all_tasks_blocked()
        began = time.perf_counter()
        go.set()
    return Run(samples, time.perf_counter() - began), replies


async def _confirmed_race(
    clients: Sequence[Caller], tool: str, **arguments: Any
) -> tuple[Run, list[Reply]]:
    held = []
    for caller in clients:
        asked = await caller(tool, **arguments)
        if asked.code != "CONFIRMATION_REQUIRED":
            raise RuntimeError(f"{tool} answered {asked} instead of asking for a confirmation")
        held.append(asked.details["confirmation_token"])
    return await _all_at_once(
        clients,
        lambda place, caller: caller(tool, **arguments, confirmation_token=held[place]),
    )


async def approvals(store: Store, clients: Sequence[Caller]) -> Outcome:
    started = _set_up(
        store, APPLICANT, "start_process_instance", process_key=ANY_OF, form=FORM
    ).instance_id
    with store.read() as tx:
        task_id = tx.scalars(select(tasks.c.id).where(tasks.c.instance_id == started)).one()
    run, replies = await _confirmed_race(clients, "approve_request", task_id=task_id)
    with store.read() as tx:
        won = tx.scalars(
            select(func.count())
            .select_from(audit_log)
            .where(
                audit_log.c.target_id == started,
                audit_log.c.tool == "approve_request",
                audit_log.c.outcome == "ok",
            )
        ).one()
        status = tx.scalars(select(instances.c.status).where(instances.c.id == started)).one()
    if (status == "completed") != (won > 0):
        raise RuntimeError(f"{started} is {status}, but {won} approvals are in the audit log")
    return Outcome(run, sum(reply.ok for reply in replies), won)


async def starts(store: Store, clients: Sequence[Caller]) -> Outcome:
    key = f"race-{uuid.uuid4()}"
    arguments = {"process_key": "purchase_approval", "form": FORM, "idempotency_key": key}
    with store.read() as tx:
        before = tx.scalars(select(func.count()).select_from(instances)).one()
    run, replies = await _all_at_once(
        clients, lambda _, caller: caller("start_process_instance", **arguments)
    )
    with store.read() as tx:
        after = tx.scalars(select(func.count()).select_from(instances)).one()
        stored = tx.scalars(
            select(func.count()).select_from(idempotency_keys).where(idempotency_keys.c.key == key)
        ).one()
    found = {reply.data["instance_id"] for reply in replies if reply.ok}
    if len(found) > 1 or stored != after - before:
        raise RuntimeError(f"one key led to {found}, {after - before} requests, {stored} keys")
    created = sum(reply.ok and not reply.data["is_replay"] for reply in replies)
    return Outcome(run, created, after - before)


async def publishes(store: Store, clients: Sequence[Caller]) -> Outcome:
    _set_up(store, ADMIN, "create_draft_from_published", process_key=REVISED)

    def published() -> int:
        versions = select(func.count()).select_from(process_versions)
        wanted = process_versions.c.process_key == REVISED, process_versions.c.status == "published"
        with store.read() as tx:
            return tx.scalars(versions.where(*wanted)).one()

    before = published()
    run, replies = await _confirmed_race(clients, "publish_process", process_key=REVISED)
    return Outcome(run, sum(reply.ok for reply in replies), published() - before)


Race = Callable[[Store, Sequence[Caller]], Awaitable[Outcome]]
RACES: dict[str, tuple[Race, list[UserId]]] = {
    "100 approvals of one any-of task": (approvals, contenders("approver", APPROVALS)),
    "50 starts with one idempotency_key": (starts, [APPLICANT] * STARTS),
    "16 publishes of one draft": (publishes, contenders("admin", PUBLISHES)),
}


async def _run(dataset: Dataset, server: Server | None, runs: int) -> dict[str, list[Outcome]]:
    store = dataset.store()
    result: dict[str, list[Outcome]] = {}
    for name, (race, people) in RACES.items():
        async with callers(dataset, server, people, agrees=False) as clients:
            result[name] = [await race(store, clients) for _ in range(runs)]
    return result


def race_report(dataset: Dataset, mode: Mode, runs: int) -> Any:
    store = dataset.store()
    with store.read() as tx:
        prepared = contenders("admin", 1)[0] in load_directory(tx).users
    if not prepared:
        prepare(store)
    everyone = [user for _, people in RACES.values() for user in people]
    with serving_for(dataset, mode, everyone) as server:
        outcomes = anyio.run(_run, dataset, server, runs)
    return {
        "load_average": os.getloadavg()[0],
        "races": {
            name: {
                "winners_of_each_run": [one.winners for one in done],
                "winners_in_database_of_each_run": [one.winners_in_database for one in done],
                "seconds_of_each_run": [round(one.run.seconds, 2) for one in done],
                "calls_per_second": round(
                    sum(len(one.run.samples) for one in done)
                    / sum(one.run.seconds for one in done),
                    1,
                ),
                **summary([one.run for one in done]),
            }
            for name, done in outcomes.items()
        },
        "logged": logged(dataset),
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.race", description=__doc__)
    parser.add_argument("--mode", choices=["direct", "http"], required=True)
    parser.add_argument("--runs", type=int, default=RUNS)
    parser.add_argument(
        "--dataset", type=Path, help="a directory that bench.seed kept. By default a new one"
    )
    add_seed_options(parser)
    options = parser.parse_args()
    with refusals_as_exit():
        dataset = existing_dataset(options.dataset) if options.dataset else make_from(options, None)
        with deleted_afterwards(dataset, options.keep):
            print(json.dumps(race_report(dataset, options.mode, options.runs), indent=2))


if __name__ == "__main__":
    main()
