"""What bounds the numbers: python -m bench.limits

Every look-up runs once more under a profiler, and the mixed load runs again with a clock on the
write lock. On PostgreSQL, which has no such lock, it runs again while someone watches what the
connections are doing. All of that slows the work down, so none of this is a result. It explains the
results.
"""

import argparse
import cProfile
import json
import pstats
import sqlite3
import statistics
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import anyio
from sqlalchemy import URL, Engine, create_engine, event, text

from bench.callers import answer, running_tool
from bench.dataset import (
    Dataset,
    add_postgres_options,
    deleted_afterwards,
    existing_dataset,
    in_postgres,
    refusals_as_exit,
)
from bench.load import CLIENTS, MIXED_RUNS, READS, Lookup, lookups, mixed, seats, serving_for
from bench.seed import add_seed_options, make_from
from bench.stats import Run, by_code, milliseconds, spread
from flowforge.store import Store, Tx, load_directory

FUNCTIONS = 6
Statement = tuple[str, Any]


def profiled(store: Store, dataset: Dataset, lookup: Lookup) -> dict[str, Any]:
    with store.read() as tx:
        principal = load_directory(tx).principal(lookup.user)
    tool, arguments = lookup.calls[0]
    answer(store, principal, None, tool, arguments)  # opens the file

    spent: defaultdict[str, float] = defaultdict(float)
    times: Counter[str] = Counter()
    values: dict[str, Any] = {}
    began = 0.0

    def before(*_: Any) -> None:
        nonlocal began
        began = time.perf_counter()

    def after(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        spent[statement] += time.perf_counter() - began
        times[statement] += 1
        values[statement] = parameters

    profile = cProfile.Profile()
    event.listen(Engine, "before_cursor_execute", before)
    event.listen(Engine, "after_cursor_execute", after)
    try:
        started = time.perf_counter()
        profile.runcall(answer, store, principal, None, tool, arguments)
        total = time.perf_counter() - started
    finally:
        event.remove(Engine, "before_cursor_execute", before)
        event.remove(Engine, "after_cursor_execute", after)

    own = {
        f"{Path(file).name}:{name}" if file != "~" else name: tottime
        for (file, _, name), (_, _, tottime, _, _) in pstats.Stats(profile).stats.items()  # type: ignore[attr-defined]
    }
    in_sqlite = sum(seconds for name, seconds in own.items() if "'sqlite3." in name)
    if dataset.url:
        inside = {"share_waiting_for_postgresql": round(sum(spent.values()) / total, 2)}
    else:
        inside = {"share_in_sqlite": round(in_sqlite / total, 2)}
    slowest = max(spent, key=lambda statement: spent[statement])
    return {
        "profiled_ms": round(total * 1000, 1),
        **inside,
        "statements": sum(times.values()),
        "slowest_statement": {
            "sql": " ".join(slowest.split()),
            "times": times[slowest],
            "share_of_the_call": round(spent[slowest] / total, 2),
            "plan": plan(dataset, (slowest, values[slowest])),
        },
        "most_own_time": {
            name: f"{seconds / total:.0%}"
            for name, seconds in sorted(own.items(), key=lambda item: -item[1])[:FUNCTIONS]
        },
    }


def plan(dataset: Dataset, statement: Statement) -> list[str]:
    if dataset.url:
        with dataset.store().read() as tx:
            found = tx.connection().exec_driver_sql(f"EXPLAIN {statement[0]}", statement[1])
            return [row[0] for row in found]
    with closing(sqlite3.connect(dataset.database)) as conn:
        return [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {statement[0]}", statement[1])]


@dataclass(frozen=True)
class Hold:
    """One transaction that asked for the write lock."""

    holder: str  # the tool, and whether it was its preview
    waited: float
    held: float | None  # None when it never got the lock


class ClockedStore(Store):
    """Notes how long each transaction waited for the write lock and how long it then held it."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.holds: list[Hold] = []
        self._guard = threading.Lock()

    @contextmanager
    def write(self) -> Iterator[Tx]:
        with self._clocked("write", super().write) as tx:
            yield tx

    @contextmanager
    def preview(self) -> Iterator[Tx]:
        with self._clocked("preview", super().preview) as tx:
            yield tx

    @contextmanager
    def _clocked(self, kind: str, transaction: Any) -> Iterator[Tx]:
        asked = time.perf_counter()
        got = None
        try:
            with transaction() as tx:
                got = time.perf_counter()
                yield tx
        finally:
            ended = time.perf_counter()
            with self._guard:
                self.holds.append(
                    Hold(
                        f"{running_tool.get()}, {kind}",
                        (got or ended) - asked,
                        ended - got if got else None,
                    )
                )


class ClockedDataset(Dataset):
    def store(self) -> ClockedStore:
        return _clocked_store(self.database)


@cache
def _clocked_store(database: Path) -> ClockedStore:
    return ClockedStore(database)


def lock_report(
    dataset: Dataset, seed: int, clients: int, reads: float, seconds: float, runs: int
) -> Any:
    clocked = ClockedDataset(dataset.directory)
    store = clocked.store()
    team = seats(dataset.store(), clients, seed)
    each = []
    with serving_for(dataset, "direct", []):
        for _ in range(runs):
            store.holds.clear()
            [done] = anyio.run(mixed, clocked, None, team, reads, seconds, 1)
            each.append(_lock_use(store.holds, done.run))
    return {
        "write_lock_held_share_of_the_time": spread(
            [one["write_lock_held_share_of_the_time"] for one in each]
        ),
        "runs": each,
    }


def _lock_use(holds: Sequence[Hold], run: Run) -> dict[str, Any]:
    held: defaultdict[str, list[float]] = defaultdict(list)
    for hold in holds:
        if hold.held is not None:
            held[hold.holder].append(hold.held)
    return {
        "seconds": round(run.seconds, 1),
        "by_code": by_code(run.samples),
        "write_lock_held_share_of_the_time": round(sum(map(sum, held.values())) / run.seconds, 4),
        "share_of_all_caller_time_spent_waiting_for_it": round(
            sum(hold.waited for hold in holds) / sum(sample.seconds for sample in run.samples), 4
        ),
        "longest_wait_ms": milliseconds(max(hold.waited for hold in holds)),
        "holders": {
            name: {
                "times": len(times),
                "share_of_the_time": round(sum(times) / run.seconds, 4),
                "median_ms": milliseconds(statistics.median(times)),
                "longest_ms": milliseconds(max(times)),
            }
            for name, times in sorted(held.items(), key=lambda item: -sum(item[1]))
        },
    }


class Backends:
    """Looks 50 times a second at what the connections of a PostgreSQL database are doing."""

    def __init__(self, url: URL) -> None:
        self._engine = create_engine(url, isolation_level="AUTOCOMMIT")
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._look, daemon=True)
        self._looks = 0
        self._doing: Counter[str] = Counter()
        self._most = 0

    def __enter__(self) -> "Backends":
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._done.set()
        self._thread.join()
        self._engine.dispose()

    def _look(self) -> None:
        with self._engine.connect() as conn:
            while not self._done.wait(0.02):
                rows = conn.execute(text(ACTIVITY)).all()
                self._looks += 1
                self._most = max(self._most, len(rows))
                self._doing.update(row[0] for row in rows)

    def report(self) -> dict[str, Any]:
        """`running` has a processor or waits for one, because PostgreSQL cannot tell these apart.
        `in a transaction, waiting for the server` is the time that Python takes between two
        statements."""
        return {
            "looks": self._looks,
            "most_connections": self._most,
            "connections_on_average": {
                doing: round(times / self._looks, 2) for doing, times in self._doing.most_common()
            },
        }


ACTIVITY = """
    SELECT CASE
        WHEN state = 'idle' THEN 'idle'
        WHEN state LIKE 'idle in transaction%' THEN 'in a transaction, waiting for the server'
        WHEN wait_event IS NULL THEN 'running'
        ELSE wait_event_type || ': ' || wait_event
    END
    FROM pg_stat_activity
    WHERE datname = current_database() AND backend_type = 'client backend'
        AND pid <> pg_backend_pid()
"""


def activity_report(dataset: Dataset, seed: int, seconds: float) -> Any:
    assert dataset.url
    team = seats(dataset.store(), CLIENTS, seed)
    with serving_for(dataset, "http", [seat.user for seat in team]) as server:
        with Backends(dataset.url) as backends:
            [done] = anyio.run(mixed, dataset, server, team, READS, seconds, 1)
    return {
        "seconds": round(done.run.seconds, 1),
        "by_code": by_code(done.run.samples),
        "server_cpu": done.server_cpu,
        "generator_cpu": done.generator_cpu,
        **backends.report(),
    }


def limits_report(dataset: Dataset, seed: int, seconds: float) -> Any:
    store = dataset.store()
    look_ups = {lookup.name: profiled(store, dataset, lookup) for lookup in lookups(store, seed)}
    if dataset.url:  # nobody waits for a lock of the whole database there
        return {"look_ups": look_ups, "mixed_http": activity_report(dataset, seed, seconds)}
    return {
        "look_ups": look_ups,
        "mixed_direct": lock_report(dataset, seed, CLIENTS, READS, seconds, MIXED_RUNS),
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.limits", description=__doc__)
    parser.add_argument("--seconds", type=float, default=20, help="of the mixed load")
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
            print(json.dumps(limits_report(dataset, options.seed, options.seconds), indent=2))


if __name__ == "__main__":
    main()
