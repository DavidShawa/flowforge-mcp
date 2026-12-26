"""Many people want the same thing at once: python -m bench.race --mode http

Exactly one approval, one new request and one publication may win. Everyone gets a confirmation
token first, so the race is about the calls that change something. The outcome is read back from the
database, and not only from the answers. A run in which anything else happened is listed under
`misses`, and then the exit status is 1.

One server works on 40 calls at a time and lets the others wait. With --servers 5, 200 callers can
all be in the database at once. With --busy 12, twelve processes that only compute run beside them.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import anyio
from sqlalchemy import func, insert, select

from bench.callers import (
    Caller,
    Reply,
    Server,
    answer,
    callers,
    logged,
    logging_here,
    serving_with,
)
from bench.dataset import (
    Dataset,
    add_postgres_options,
    deleted_afterwards,
    existing_dataset,
    in_postgres,
    refusals_as_exit,
)
from bench.load import Mode
from bench.seed import add_seed_options, make_from
from bench.stats import (
    Run,
    Sample,
    arguments_without_password,
    by_code,
    database,
    machine,
    now,
    summary,
)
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
    misses: list[str] = field(default_factory=list)  # what else than one winner there was


def contenders(kind: str, count: int) -> list[UserId]:
    return [UserId(f"race_{kind}{number:03d}") for number in range(count)]


def prepare(store: Store, approvals: int) -> None:
    """The contenders, and two processes of their own, unless an earlier race left them there. The
    seeded requests stay as they are."""
    with store.read() as tx:
        there = load_directory(tx).users
    people = [
        User(id_, f"Contender {id_[5:]}", DepartmentId("it"), frozenset({role}))
        for kind, count, role in (
            ("approver", approvals, Role.IT),
            ("admin", PUBLISHES, Role.ADMIN),
        )
        for id_ in contenders(kind, count)
        if id_ not in there
    ]
    if people:
        with store.write() as tx:
            tx.execute(insert(users), [asdict(u) | {"roles": sorted(u.roles)} for u in people])
    if contenders("admin", 1)[0] in there:
        return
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
        winners = tx.scalars(
            select(audit_log.c.actor_id).where(
                audit_log.c.target_id == started,
                audit_log.c.tool == "approve_request",
                audit_log.c.outcome == "ok",
            )
        ).all()
        status = tx.scalars(select(instances.c.status).where(instances.c.id == started)).one()
        approvers = tx.scalars(
            select(tasks.c.acted_by).where(
                tasks.c.instance_id == started, tasks.c.status == "approved"
            )
        ).all()
    misses = _unexpected(run, {"ok": 1, "INVALID_STATE": len(clients) - 1})
    if status != "completed" or len(approvers) != 1 or winners != approvers:
        misses.append(f"{started} is {status}, approved by {approvers}, in the log by {winners}")
    return Outcome(run, sum(reply.ok for reply in replies), len(approvers), misses)


def _unexpected(run: Run, expected: dict[str, int]) -> list[str]:
    codes = by_code(run.samples)
    return [] if codes == expected else [f"answers {codes} and not {expected}"]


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
    created = sum(reply.ok and not reply.data["is_replay"] for reply in replies)
    misses = _unexpected(run, {"ok": len(clients)})
    if (len(found), created, after - before, stored) != (1, 1, 1, 1):
        misses.append(
            f"{len(found)} ids in the answers, {created} of them new, {after - before} requests "
            f"and {stored} keys in the database"
        )
    return Outcome(run, created, after - before, misses)


async def publishes(store: Store, clients: Sequence[Caller]) -> Outcome:
    _set_up(store, ADMIN, "create_draft_from_published", process_key=REVISED)

    def published() -> int:
        versions = select(func.count()).select_from(process_versions)
        wanted = process_versions.c.process_key == REVISED, process_versions.c.status == "published"
        with store.read() as tx:
            return tx.scalars(versions.where(*wanted)).one()

    before = published()
    run, replies = await _confirmed_race(clients, "publish_process", process_key=REVISED)
    misses = _unexpected(run, {"ok": 1, "INVALID_STATE": len(clients) - 1})
    if (added := published() - before) != 1:
        misses.append(f"{added} versions were published")
    return Outcome(run, sum(reply.ok for reply in replies), added, misses)


Race = Callable[[Store, Sequence[Caller]], Awaitable[Outcome]]


def races(approvals_: int, starts_: int) -> dict[str, tuple[Race, list[UserId]]]:
    return {
        f"{approvals_} approvals of one any-of task": (
            approvals,
            contenders("approver", approvals_),
        ),
        f"{starts_} starts with one idempotency_key": (starts, [APPLICANT] * starts_),
        f"{PUBLISHES} publishes of one draft": (publishes, contenders("admin", PUBLISHES)),
    }


@asynccontextmanager
async def _connected(
    dataset: Dataset, servers: Sequence[Server], people: list[UserId]
) -> AsyncIterator[list[Caller]]:
    """Without a server they call directly. With several, they are spread over them evenly."""
    if not servers:
        async with callers(dataset, None, people, agrees=False) as direct:
            yield direct
        return
    async with AsyncExitStack() as open_:
        clients: list[Caller] = []
        for place, server in enumerate(servers):
            share = people[place :: len(servers)]
            if share:
                clients += await open_.enter_async_context(
                    callers(dataset, server, share, agrees=False)
                )
        yield clients


async def _run(
    dataset: Dataset,
    servers: Sequence[Server],
    wanted: dict[str, tuple[Race, list[UserId]]],
    runs: int,
) -> dict[str, list[Outcome]]:
    store = dataset.store()
    result: dict[str, list[Outcome]] = {}
    for name, (race, people) in wanted.items():
        async with _connected(dataset, servers, people) as clients:
            result[name] = [await race(store, clients) for _ in range(runs)]
    return result


@contextmanager
def _busy(processes: int) -> Iterator[None]:
    """That many processes keep a core each busy, as other programs on the machine would."""
    running = [
        subprocess.Popen([sys.executable, "-c", "while True: pass"]) for _ in range(processes)
    ]
    try:
        if running:
            time.sleep(1)
        yield
    finally:
        for process in running:
            process.kill()
            process.wait()


def race_report(
    dataset: Dataset,
    mode: Mode,
    runs: int,
    *,
    approvals: int = APPROVALS,
    starts: int = STARTS,
    servers: int = 1,
    busy: int = 0,
) -> Any:
    prepare(dataset.store(), approvals)
    wanted = races(approvals, starts)
    everyone = [user for _, people in wanted.values() for user in people]
    if mode == "http":
        with serving_with(servers, dataset, everyone) as running, _busy(busy):
            outcomes = anyio.run(_run, dataset, running, wanted, runs)
    else:
        with logging_here(dataset), _busy(busy):
            outcomes = anyio.run(_run, dataset, [], wanted, runs)
    return {
        "load_average": os.getloadavg()[0],
        "servers": servers if mode == "http" else None,
        "processes_that_only_compute": busy,
        "races": {
            name: {
                "winners_of_each_run": [one.winners for one in done],
                "winners_in_database_of_each_run": [one.winners_in_database for one in done],
                "misses_of_each_run": [one.misses for one in done],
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
    parser.add_argument("--approvals", type=int, default=APPROVALS, help="callers of that race")
    parser.add_argument("--starts", type=int, default=STARTS, help="callers of that race")
    parser.add_argument("--servers", type=int, default=1, help="on the one database, over HTTP")
    parser.add_argument(
        "--busy", type=int, default=0, help="processes that only compute, beside the race"
    )
    parser.add_argument(
        "--dataset", type=Path, help="a directory that bench.seed kept. By default a new one"
    )
    add_postgres_options(parser)
    add_seed_options(parser)
    options = parser.parse_args()
    with refusals_as_exit():
        dataset = existing_dataset(options.dataset) if options.dataset else make_from(options, None)
        with deleted_afterwards(dataset, options.keep):
            dataset = in_postgres(dataset, options)
            report = {
                "command": f"uv run python -m bench.race {arguments_without_password()}",
                "began": now(),
                "machine": machine(),
                "database": database(dataset),
                **race_report(
                    dataset,
                    options.mode,
                    options.runs,
                    approvals=options.approvals,
                    starts=options.starts,
                    servers=options.servers,
                    busy=options.busy,
                ),
            }
            print(json.dumps(report, indent=2))
    missed = [miss for race in report["races"].values() for miss in race["misses_of_each_run"]]
    sys.exit(1 if any(missed) else 0)


if __name__ == "__main__":
    main()
