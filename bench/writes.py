"""Many clients that mostly write, on SQLite and on PostgreSQL:

    python -m bench.writes --dataset DIR --url postgresql+psycopg://... --servers 1 4

SQLite lets one transaction write at a time, and PostgreSQL many. This is the load that should show
it. In each round every number of servers is measured on both databases, one right after the other,
and the next round takes them in the opposite order. So what else the machine does favours neither.

The clients live in processes of their own, because one Python process cannot ask fast enough for
several servers. Everyone is an applicant who starts requests and looks things up. So the load does
not run out of tasks, and nobody waits for a request of someone else.
"""

import argparse
import json
import multiprocessing
import os
import time
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import nullcontext
from multiprocessing.synchronize import Barrier
from pathlib import Path
from random import Random
from typing import Any

import anyio

from bench.callers import Address, callers, logged, serving_with
from bench.dataset import (
    Dataset,
    Refused,
    add_postgres_options,
    deleted_afterwards,
    existing_dataset,
    in_postgres,
    refusals_as_exit,
)
from bench.limits import Backends
from bench.load import RECENT, Seat, newest_visible_to, timed, with_requests
from bench.seed import SEED, say
from bench.stats import (
    Run,
    Sample,
    arguments_without_password,
    by_operation,
    database,
    machine,
    now,
    summary,
    throughput,
)

_start: Barrier


def _wait_for(start: Barrier) -> None:
    global _start
    _start = start


def _clients(
    server: Address, team: Sequence[Seat], reads: float, seconds: float
) -> tuple[list[Sample], float, float]:
    """In a process of their own. Returns the calls, how long they took and the processor time."""
    return anyio.run(_work, server, team, reads, seconds)


async def _work(
    server: Address, team: Sequence[Seat], reads: float, seconds: float
) -> tuple[list[Sample], float, float]:
    samples: list[Sample] = []
    nowhere = Dataset(Path())  # only a direct caller needs one
    async with callers(nowhere, server, [seat.user for seat in team]) as clients:
        await anyio.to_thread.run_sync(_start.wait)
        began, cpu = time.perf_counter(), time.process_time()

        async def work(place: int) -> None:
            while time.perf_counter() < began + seconds:
                tool, arguments = team[place].next(reads)
                samples.append(await timed(clients[place], tool, tool, arguments))

        async with anyio.create_task_group() as group:
            for place in range(len(team)):
                group.start_soon(work, place)
        return samples, time.perf_counter() - began, time.process_time() - cpu


def applicants(dataset: Dataset, clients: int, seed: int) -> list[Seat]:
    with dataset.store().read() as tx:
        people = Random(seed).sample(with_requests(tx), clients)
        return [
            Seat(user, True, newest_visible_to(tx, user, RECENT), Random(f"{seed}/{place}"))
            for place, user in enumerate(people)
        ]


def measure(
    dataset: Dataset,
    *,
    seed: int,
    servers: int,
    clients: int,
    generators: int,
    reads: float,
    seconds: float,
    watched: bool = False,
) -> tuple[Run, dict[str, Any]]:
    """One run, and what the processes did meanwhile. Being watched slows PostgreSQL a little."""
    team = applicants(dataset, clients, seed)
    start = multiprocessing.get_context("spawn").Barrier(generators + 1)
    with (
        serving_with(servers, dataset, [seat.user for seat in team]) as running,
        ProcessPoolExecutor(
            generators, multiprocessing.get_context("spawn"), _wait_for, (start,)
        ) as pool,
    ):
        shares = [
            pool.submit(
                _clients,
                Address(running[place % servers].url, running[place % servers].tokens),
                team[place::generators],
                reads,
                seconds,
            )
            for place in range(generators)
        ]
        start.wait(120)
        cpu = [server.cpu_seconds() for server in running]
        backends = Backends(dataset.url) if watched and dataset.url else None
        with backends or nullcontext():
            done = [share.result() for share in shares]
        used = [server.cpu_seconds() - before for server, before in zip(running, cpu, strict=True)]
    elapsed = max(took for _, took, _ in done)
    run = Run([sample for samples, _, _ in done for sample in samples], elapsed)
    starts = sum(s.operation == "start_process_instance" for s in run.samples)
    log = logged(dataset)
    return run, {
        "share_of_starts": round(starts / len(run.samples), 3),
        "server_cpu": [round(one / elapsed, 2) for one in used],
        "generator_cpu": [round(one / took, 2) for _, took, one in done],
        "load_average": round(os.getloadavg()[0], 1),
        "calls_without_an_audit_row": log["calls_without_an_audit_row"],
        "exceptions": log["exceptions"],
        **({"postgresql": backends.report()} if backends else {}),
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.writes", description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True, help="that bench.seed kept")
    add_postgres_options(parser)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--servers", type=int, nargs="+", default=[1, 4, 8], help="on one database")
    parser.add_argument("--clients", type=int, default=64)
    parser.add_argument("--generators", type=int, default=8, help="processes with the clients")
    parser.add_argument("--reads", type=float, default=0.2)
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--rounds", type=int, default=5)
    options = parser.parse_args()
    began = now()
    with refusals_as_exit(), deleted_afterwards(existing_dataset(options.dataset), True) as file:
        if options.url is None:
            raise Refused("--url is missing. This compares the dataset with its copy.")
        if any(options.generators % servers for servers in options.servers):
            raise Refused("--generators has to be a multiple of each number in --servers.")
        copy = in_postgres(file, options)
        both = {"sqlite": file, "postgresql": copy}
        cells = [(name, servers) for servers in options.servers for name in both]
        runs: dict[tuple[str, int], list[tuple[Run, dict[str, Any]]]] = {c: [] for c in cells}
        settings = {
            name: getattr(options, name) for name in ("clients", "generators", "reads", "seconds")
        }
        databases = {name: database(dataset) for name, dataset in both.items()}
        for round_ in range(options.rounds):
            for cell in cells if round_ % 2 == 0 else reversed(cells):
                name, servers = cell
                run, around = measure(
                    both[name], seed=options.seed + round_, servers=servers, **settings
                )
                runs[cell].append((run, around))
                say(f"round {round_ + 1}, {name}, {servers} servers: {throughput([run])}")
        watched = {}
        for name, servers in cells:
            _, watched[name, servers] = measure(
                both[name], seed=options.seed, servers=servers, watched=True, **settings
            )
    report = {
        "began": began,
        "command": f"uv run python -m bench.writes {arguments_without_password()}",
        "machine": machine(),
        "databases": databases,
        "load": settings,
        "results": [
            {
                "database": name,
                "servers": servers,
                "successful_calls_per_second": throughput([run for run, _ in done]),
                "successful_calls_per_second_of_each_run": [
                    throughput([run])["median"] for run, _ in done
                ],
                "all": summary([run for run, _ in done]),
                "operations": by_operation([run for run, _ in done]),
                "around_each_run": [around for _, around in done],
                "in_a_separate_run_that_was_watched": watched[name, servers],
            }
            for (name, servers), done in runs.items()
        ],
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
