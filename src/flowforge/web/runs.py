"""The load tests and the races whose reports are in docs/bench/, side by side.

Every number is one that a report has. Only where a report has several sets of the same runs, they
are taken together here: the median and the range over all runs, and the total of the calls.
"""

import json
from collections.abc import Callable, Iterable
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from statistics import median
from typing import Any, Literal, TypeVar

from pydantic import BaseModel

T = TypeVar("T")
_HERE = Path(__file__)
# In a checkout, and in an installed package, which gets a copy when it is built.
PLACES = (_HERE.parents[3] / "docs/bench", _HERE.parents[1] / "bench_reports")
RunName = Literal["before", "sqlite", "postgres"]
REPORTS: dict[RunName, str] = {
    "before": "baseline.json",
    "sqlite": "phase4_sqlite.json",  # of the same day as the one below
    "postgres": "phase4_pg.json",
}
WRITES = "phase4_writes.json"
RACES = "phase4_races.json"
RACE = "approvals of one any-of task"  # its name in the report, after the number of callers


class Spread(BaseModel):
    """Over the runs."""

    median: float
    min: float
    max: float


class Machine(BaseModel):
    cpu: str
    cores: int
    memory_gb: int
    system: str


class VirtualMachine(BaseModel):
    cores: int
    memory_gb: int


class Database(BaseModel):
    product: str
    virtual_machine: VirtualMachine | None  # None when it ran on the machine itself


class Dataset(BaseModel):
    requests: int
    audit_rows: int


class Measured(BaseModel):
    """Many clients at once over HTTP, as each of them saw it."""

    began: datetime
    machine: Machine
    database: Database
    dataset: Dataset
    clients: int
    reads: float  # share of the calls
    runs: int
    seconds_of_each_run: float
    successful_calls_per_second: Spread
    calls: int
    busy: int
    median_ms: float
    p99_ms: float


class LoadTest(BaseModel):
    name: RunName
    report: str
    measured: Measured | None  # None as long as there is no such report


class ManyWrites(BaseModel):
    """What one database gave with one number of servers. A spread is over the runs."""

    runs: int
    successful_calls_per_second: Spread
    p99_ms: Spread
    calls: int
    busy: int


class OnServers(BaseModel):
    servers: int
    sqlite: ManyWrites
    postgresql: ManyWrites


class WriteLoad(BaseModel):
    """The same clients on one server and on several, all on one database."""

    began: list[datetime]  # of each set of runs
    machine: Machine
    sqlite: Database
    postgresql: Database
    clients: int
    reads: float  # share of the calls
    seconds_of_each_run: float
    results: list[OnServers]


class WriteTest(BaseModel):
    report: str
    measured: WriteLoad | None  # None as long as there is no such report


class Range(BaseModel):
    """The fewest and the most in one run."""

    min: int
    max: int


class Race(BaseModel):
    """Everyone approves the same task at the same moment. One of them can succeed."""

    database: Database
    callers: int
    servers: list[int]  # the runs are divided among these
    runs: int
    succeeded: Range
    invalid_state: Range
    busy: Range


class RaceTest(BaseModel):
    report: str
    measured: list[Race] | None  # None as long as there is no such report


class Reports(BaseModel):
    mixed: list[LoadTest]
    writes: WriteTest
    races: RaceTest


def read_reports() -> Reports:
    directory = next((place for place in PLACES if place.is_dir()), PLACES[0])
    return Reports(
        mixed=[
            LoadTest(name=name, report=report, measured=_measured(directory / report, _mixed))
            for name, report in REPORTS.items()
        ],
        writes=WriteTest(report=WRITES, measured=_measured(directory / WRITES, _writes)),
        races=RaceTest(report=RACES, measured=_measured(directory / RACES, _races)),
    )


def _measured(path: Path, parse: Callable[[Any], T]) -> T | None:
    try:
        written = path.stat()
    except FileNotFoundError:
        return None
    parsed: T = _parsed(path, parse, written.st_mtime_ns, written.st_size)
    return parsed


@lru_cache(maxsize=len(REPORTS) + 2)
def _parsed(path: Path, parse: Callable[[Any], Any], _mtime_ns: int, _size: int) -> Any:
    """Once for each version of a report, because anyone can ask at any time."""
    return parse(json.loads(path.read_text("utf-8")))


def _mixed(report: Any) -> Measured:
    load = report["mixed"]["http"]
    every_call = load["all"]
    return Measured.model_validate(
        {
            "began": report["began"],
            "machine": report["machine"],
            "database": report.get("database") or _file_of(report["machine"]),
            "dataset": report["dataset"],
            **{name: load[name] for name in ("clients", "reads", "seconds_of_each_run")},
            "successful_calls_per_second": load["successful_calls_per_second"],
            **{name: every_call[name] for name in ("runs", "calls", "median_ms", "p99_ms")},
            "busy": every_call["by_code"].get("BUSY", 0),
        }
    )


def _file_of(machine: dict[str, str]) -> dict[str, str | None]:
    """The first reports are from when there was only SQLite, and do not name the database."""
    return {"product": f"SQLite {machine['sqlite']}", "virtual_machine": None}


def _writes(report: Any) -> WriteLoad:
    sets = list(report.values())
    first = sets[0]

    def together(database: str, servers: int) -> ManyWrites:
        results = [
            result
            for one in sets
            for result in one["results"]
            if (result["database"], result["servers"]) == (database, servers)
        ]
        calls = [result["all"] for result in results]
        return ManyWrites(
            runs=sum(one["runs"] for one in calls),
            successful_calls_per_second=_spread(
                rate
                for result in results
                for rate in result["successful_calls_per_second_of_each_run"]
            ),
            p99_ms=_spread(p99 for one in calls for p99 in one["p99_ms_of_each_run"]),
            calls=sum(one["calls"] for one in calls),
            busy=sum(one["by_code"].get("BUSY", 0) for one in calls),
        )

    return WriteLoad(
        began=[one["began"] for one in sets],
        machine=first["machine"],
        sqlite=first["databases"]["sqlite"],
        postgresql=first["databases"]["postgresql"],
        clients=first["load"]["clients"],
        reads=first["load"]["reads"],
        seconds_of_each_run=first["load"]["seconds"],
        results=[
            OnServers(
                servers=servers,
                sqlite=together("sqlite", servers),
                postgresql=together("postgresql", servers),
            )
            for servers in sorted({result["servers"] for result in first["results"]})
        ],
    )


def _spread(values: Iterable[float]) -> Spread:
    known = list(values)
    return Spread(median=round(median(known), 2), min=min(known), max=max(known))


def _races(report: Any) -> list[Race]:
    """With as many callers on the same database it is one race, whatever the servers."""
    alike: dict[tuple[int, str], list[Any]] = {}
    for part in report.values():
        for name, race in part["races"].items():
            if name.endswith(RACE):
                callers = race["calls"] // race["runs"]
                alike.setdefault((callers, part["database"]["product"]), []).append((part, race))
    return [_race(callers, alike[callers, product]) for callers, product in sorted(alike)]


def _race(callers: int, parts: list[Any]) -> Race:
    answers = [codes for _, race in parts for codes in race["by_code_of_each_run"]]

    def in_each_run(code: str) -> Range:
        counts = [codes.get(code, 0) for codes in answers]
        return Range(min=min(counts), max=max(counts))

    return Race(
        database=parts[0][0]["database"],
        callers=callers,
        servers=sorted({part["servers"] for part, _ in parts}),
        runs=len(answers),
        succeeded=in_each_run("ok"),
        invalid_state=in_each_run("INVALID_STATE"),
        busy=in_each_run("BUSY"),
    )
