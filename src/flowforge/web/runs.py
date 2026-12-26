"""The load tests whose reports are in docs/bench/, side by side.

Nothing is computed here. Every number is one that a report has.
"""

import json
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

_HERE = Path(__file__)
# In a checkout, and in an installed package, which gets a copy when it is built.
PLACES = (_HERE.parents[3] / "docs/bench", _HERE.parents[1] / "bench_reports")
RunName = Literal["before", "sqlite", "postgres"]
REPORTS: dict[RunName, str] = {
    "before": "baseline.json",
    "sqlite": "phase4_sqlite.json",  # of the same day as the one below
    "postgres": "phase4_pg.json",
}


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


def read_load_tests() -> list[LoadTest]:
    directory = next((place for place in PLACES if place.is_dir()), PLACES[0])
    return [
        LoadTest(name=name, report=report, measured=_measured(directory / report))
        for name, report in REPORTS.items()
    ]


def _measured(path: Path) -> Measured | None:
    try:
        written = path.stat()
    except FileNotFoundError:
        return None
    return _parsed(path, written.st_mtime_ns, written.st_size)


@lru_cache(maxsize=len(REPORTS))
def _parsed(path: Path, _mtime_ns: int, _size: int) -> Measured:
    """Once for each version of a report, because anyone can ask at any time."""
    report = json.loads(path.read_text("utf-8"))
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
