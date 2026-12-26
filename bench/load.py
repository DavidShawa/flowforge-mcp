"""How long calls take: python -m bench.load --mode http --clients 16 --reads 0.8 --seconds 15

The workload `single` has one client that repeats the important look-ups one after the other. The
workload `mixed` has many clients at once that read, start requests and approve them.
"""

import argparse
import json
import os
import time
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from random import Random
from typing import Any, Literal

import anyio
from sqlalchemy import func, select

from bench.callers import Caller, Server, callers, logged, logging_here, serving_with
from bench.company import ITEMS, purchase_form
from bench.dataset import (
    Dataset,
    add_postgres_options,
    deleted_afterwards,
    existing_dataset,
    in_postgres,
    refusals_as_exit,
)
from bench.seed import add_seed_options, make_from
from bench.stats import Run, Sample, by_operation, summary, throughput
from flowforge.core.directory import Role, UserId
from flowforge.store import Store, Tx, find_instances, load_directory
from flowforge.store.schema import instances, task_candidates, tasks

Mode = Literal["direct", "http"]
Operation = tuple[str, dict[str, Any]]

SINGLE_RUNS = 5
SINGLE_ROUNDS = 20  # in each run, so that every quick look-up has 100 samples
MIXED_RUNS = 5
MIXED_SECONDS = 20.0  # One look-up takes ten, so a shorter run would be left to chance.
CLIENTS = 16
READS = 0.8
LOOKUPS = {
    "list_pending_approvals": 30,
    "get_instance": 40,
    "search_requests": 15,
    "get_audit_log": 15,
}
RECENT = 50  # People look at their newest requests.


# --- What the clients do ---


@dataclass
class Seat:
    """One client, the person it acts for, and what that person can work on."""

    user: UserId
    starts: bool  # an applicant starts requests, everyone else approves them
    visible: Sequence[str]
    rng: Random
    pending: deque[str] = field(default_factory=deque)
    approvals_missed: int = 0

    def next(self, reads: float) -> Operation:
        if self.rng.random() >= reads:
            if self.starts:
                form = purchase_form(self.rng)
                return "start_process_instance", {"process_key": "purchase_approval", "form": form}
            if self.pending:
                return "approve_request", {"task_id": self.pending.popleft()}
            self.approvals_missed += 1  # reported, because the mix has fewer writes then
        [tool] = self.rng.choices(list(LOOKUPS), list(LOOKUPS.values()))
        match tool:
            case "list_pending_approvals":
                return tool, {}
            case "search_requests":
                return tool, {"text": self.rng.choice(ITEMS).lower()}
        return tool, {"instance_id": self.rng.choice(self.visible)}


def holders(tx: Tx) -> list[UserId]:
    """Everyone with a pending task, those with the most first."""
    held = (
        select(task_candidates.c.user_id)
        .join(tasks)
        .where(tasks.c.status == "pending")
        .group_by(task_candidates.c.user_id)
        .order_by(func.count().desc(), task_candidates.c.user_id)
    )
    return list(tx.scalars(held))


def with_requests(tx: Tx) -> list[UserId]:
    applicant = instances.c.applicant_id
    return list(tx.scalars(select(applicant).distinct().order_by(applicant)))


def pending_of(tx: Tx, user: UserId) -> list[str]:
    held = (
        select(tasks.c.id)
        .join(task_candidates)
        .where(tasks.c.status == "pending", task_candidates.c.user_id == user)
        .order_by(tasks.c.id)
    )
    return list(tx.scalars(held))


def request_of(task_id: str) -> str:
    return task_id.rpartition("-T")[0]


def newest_visible_to(tx: Tx, user: UserId, limit: int) -> list[str]:
    found, _ = find_instances(
        tx, user, user, status=None, process_key=None, involvement=None, text="", limit=limit
    )
    return list(found)


def seats(store: Store, clients: int, seed: int) -> list[Seat]:
    """Of eight clients, four are applicants, two manage a department, one is in finance and one in
    IT. Nobody shares a request, so no approval is refused because of another client."""
    rng = Random(seed)
    with store.read() as tx:
        directory = load_directory(tx)
        waited_for = holders(tx)
        in_role = {
            role: [user for user in waited_for if role in directory.users[user].roles]
            for role in (Role.MANAGER, Role.FINANCE, Role.IT)
        }
        people = with_requests(tx)
        rng.shuffle(people)
        result = []
        taken: set[str] = set()
        for place in range(clients):
            role = {5: Role.MANAGER, 6: Role.FINANCE, 7: Role.IT, 1: Role.MANAGER}.get(place % 8)
            if role is None:
                user = people[place]
            else:
                user = in_role[role][place // 4 % len(in_role[role])]
            result.append(
                Seat(
                    user,
                    role is None,
                    newest_visible_to(tx, user, RECENT),
                    Random(f"{seed}/{place}"),
                )
            )
        # In turns, because several clients can be candidates for the same tasks.
        approvers = [seat for seat in result if not seat.starts]
        choices = {seat.user: deque(pending_of(tx, seat.user)) for seat in approvers}
        while any(choices.values()):
            for seat in approvers:
                queue = choices[seat.user]
                while queue and request_of(queue[0]) in taken:
                    queue.popleft()
                if queue:
                    taken.add(request_of(queue[0]))
                    seat.pending.append(queue.popleft())
    return result


async def timed(caller: Caller, name: str, tool: str, arguments: dict[str, Any]) -> Sample:
    began = time.perf_counter()
    reply = await caller(tool, **arguments)
    seconds = time.perf_counter() - began
    return Sample(name, seconds, reply.code, reply.answer_bytes, reply.result_bytes)


# --- One client ---


@dataclass(frozen=True)
class Lookup:
    name: str
    user: UserId
    calls: Sequence[Operation]  # taken in turn, so that no answer is asked for twice in a row
    every: int = 1  # Only in every n-th round, for a look-up that takes seconds.


def lookups(store: Store, seed: int) -> list[Lookup]:
    rng = Random(seed)
    with store.read() as tx:
        directory = load_directory(tx)
        waited_for = holders(tx)
        [busiest, manager] = [
            next(user for user in waited_for if directory.users[user].roles == {role})
            for role in (Role.FINANCE, Role.MANAGER)
        ]
        applicant = rng.choice(with_requests(tx))
        own = tx.scalars(select(instances.c.id).where(instances.c.applicant_id == applicant)).all()
    ids = rng.sample(own, min(len(own), 20))
    texts: list[Operation] = [("search_requests", {"text": item.lower()}) for item in ITEMS]
    pending: list[Operation] = [("list_pending_approvals", {})]
    return [
        Lookup("list_pending_approvals, finance approver", busiest, pending, every=20),
        Lookup("list_pending_approvals, department manager", manager, pending, every=4),
        Lookup("search_requests with text, admin", UserId("alice"), texts),
        Lookup("search_requests with text, applicant", applicant, texts),
        Lookup(
            "get_audit_log of one request, applicant",
            applicant,
            [("get_audit_log", {"instance_id": id_}) for id_ in ids],
        ),
        Lookup(
            "get_instance, applicant",
            applicant,
            [("get_instance", {"instance_id": id_}) for id_ in ids],
        ),
    ]


async def single(
    dataset: Dataset, server: Server | None, wanted: Sequence[Lookup], runs: int, rounds: int
) -> list[Run]:
    """The look-ups alternate, so that warming up and drift do not favour one of them."""
    result = []
    async with callers(dataset, server, [lookup.user for lookup in wanted]) as clients:
        for caller, lookup in zip(clients, wanted, strict=True):
            await caller(lookup.calls[0][0], **lookup.calls[0][1])  # opens files and connections
        for run in range(runs):
            samples = []
            began = time.perf_counter()
            for round_ in range(rounds):
                for caller, lookup in zip(clients, wanted, strict=True):
                    if round_ % lookup.every:
                        continue
                    tool, arguments = lookup.calls[(run * rounds + round_) % len(lookup.calls)]
                    samples.append(await timed(caller, lookup.name, tool, arguments))
            result.append(Run(samples, time.perf_counter() - began))
    return result


# --- Many clients ---


@dataclass(frozen=True)
class MixedRun:
    run: Run
    generator_cpu: float  # share of one core. Near 1 it is this tool that is measured
    server_cpu: float | None
    unaudited: int  # calls that left no audit row


async def mixed(
    dataset: Dataset,
    server: Server | None,
    team: Sequence[Seat],
    reads: float,
    seconds: float,
    runs: int,
) -> list[MixedRun]:
    result = []
    async with callers(dataset, server, [seat.user for seat in team]) as clients:
        for _ in range(runs):
            samples: list[Sample] = []
            unaudited = logged(dataset)["calls_without_an_audit_row"]
            own, theirs = time.process_time(), server.cpu_seconds() if server else 0.0
            began = time.perf_counter()

            async def work(caller: Caller, seat: Seat, until: float, into: list[Sample]) -> None:
                while time.perf_counter() < until:
                    tool, arguments = seat.next(reads)
                    into.append(await timed(caller, tool, tool, arguments))

            async with anyio.create_task_group() as group:
                for caller, seat in zip(clients, team, strict=True):
                    group.start_soon(work, caller, seat, began + seconds, samples)
            elapsed = time.perf_counter() - began
            result.append(
                MixedRun(
                    Run(samples, elapsed),
                    round((time.process_time() - own) / elapsed, 2),
                    round((server.cpu_seconds() - theirs) / elapsed, 2) if server else None,
                    logged(dataset)["calls_without_an_audit_row"] - unaudited,
                )
            )
    return result


# --- Reports ---


@contextmanager
def serving_for(dataset: Dataset, mode: Mode, users: Sequence[UserId]) -> Iterator[Server | None]:
    if mode == "http":
        with serving_with(1, dataset, users) as [server]:
            yield server
    else:
        with logging_here(dataset):
            yield None


def single_report(dataset: Dataset, mode: Mode, seed: int, runs: int, rounds: int) -> Any:
    store = dataset.store()
    wanted = lookups(store, seed)
    with store.read() as tx:
        waiting = {
            lookup.name: len(pending_of(tx, lookup.user))
            for lookup in wanted
            if lookup.name.startswith("list_pending")
        }
    with serving_for(dataset, mode, [lookup.user for lookup in wanted]) as server:
        done = anyio.run(single, dataset, server, wanted, runs, rounds)
    operations = by_operation(done)
    for name, tasks_waiting in waiting.items():
        operations[name]["pending_tasks"] = tasks_waiting
    return {"load_average": os.getloadavg()[0], "operations": operations}


def mixed_report(
    dataset: Dataset, mode: Mode, seed: int, clients: int, reads: float, seconds: float, runs: int
) -> Any:
    team = seats(dataset.store(), clients, seed)
    with serving_for(dataset, mode, [seat.user for seat in team]) as server:
        done = anyio.run(mixed, dataset, server, team, reads, seconds, runs)
    only = [one.run for one in done]
    return {
        "clients": clients,
        "reads": reads,
        "seconds_of_each_run": seconds,
        "load_average": os.getloadavg()[0],
        "successful_calls_per_second": throughput(only),
        "all": summary(only),
        "operations": by_operation(only),
        "generator_cpu_of_each_run": [one.generator_cpu for one in done],
        "server_cpu_of_each_run": [one.server_cpu for one in done] if server else None,
        "calls_without_an_audit_row_of_each_run": [one.unaudited for one in done],
        "approvals_missed": sum(seat.approvals_missed for seat in team),
        "logged": logged(dataset),
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.load", description=__doc__)
    parser.add_argument("--mode", choices=["direct", "http"], required=True)
    parser.add_argument("--workload", choices=["single", "mixed"], default="mixed")
    parser.add_argument("--clients", type=int, default=CLIENTS, help="by default %(default)s")
    parser.add_argument("--reads", type=float, default=READS, help="by default %(default)s")
    parser.add_argument("--seconds", type=float, default=MIXED_SECONDS, help="of one mixed run")
    parser.add_argument("--runs", type=int, default=MIXED_RUNS)
    parser.add_argument("--rounds", type=int, default=SINGLE_ROUNDS, help="of one single run")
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
            report = (
                single_report(dataset, options.mode, options.seed, options.runs, options.rounds)
                if options.workload == "single"
                else mixed_report(
                    dataset,
                    options.mode,
                    options.seed,
                    options.clients,
                    options.reads,
                    options.seconds,
                    options.runs,
                )
            )
            print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
