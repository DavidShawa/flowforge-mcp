"""Median, p99, spread and errors by code, and the machine that a number comes from."""

import math
import os
import platform
import sqlite3
import statistics
import subprocess
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from importlib.metadata import version
from typing import Any


@dataclass(frozen=True)
class Sample:
    """One call as its caller saw it."""

    operation: str
    seconds: float
    code: str
    answer_bytes: int
    result_bytes: int | None


@dataclass(frozen=True)
class Run:
    """What happened between the first call and the last answer."""

    samples: Sequence[Sample]
    seconds: float


def percentile(values: Sequence[float], share: float) -> float:
    """The smallest value that at least this share of the values does not exceed."""
    return sorted(values)[max(math.ceil(share * len(values)), 1) - 1]


def milliseconds(seconds: float) -> float:
    return round(seconds * 1000, 2)


def spread(values: Sequence[float]) -> dict[str, float]:
    return {"median": statistics.median(values), "min": min(values), "max": max(values)}


def by_code(samples: Iterable[Sample]) -> dict[str, int]:
    return dict(Counter(sample.code for sample in samples).most_common())


def summary(runs: Sequence[Run]) -> dict[str, Any]:
    """Latencies count every call, refused ones too, because their caller waited as well."""
    samples = [sample for run in runs for sample in run.samples]
    seconds = [sample.seconds for sample in samples]
    result: dict[str, Any] = {
        "runs": len(runs),
        "calls": len(samples),
        "median_ms": milliseconds(statistics.median(seconds)),
        "p99_ms": milliseconds(percentile(seconds, 0.99)),
        "max_ms": milliseconds(max(seconds)),
        "median_ms_of_each_run": [
            milliseconds(statistics.median(s.seconds for s in run.samples)) for run in runs
        ],
        "p99_ms_of_each_run": [
            milliseconds(percentile([s.seconds for s in run.samples], 0.99)) for run in runs
        ],
        "by_code": by_code(samples),
        "by_code_of_each_run": [by_code(run.samples) for run in runs],
        "median_answer_bytes": round(statistics.median(s.answer_bytes for s in samples)),
    }
    sizes = [s.result_bytes for s in samples if s.result_bytes is not None]
    if sizes:
        result["median_result_bytes"] = round(statistics.median(sizes))
    return result


def throughput(runs: Sequence[Run]) -> dict[str, float]:
    """Successful calls per second. A quick refusal is not work done."""
    rates = [sum(s.code == "ok" for s in run.samples) / run.seconds for run in runs]
    return {name: round(rate, 2) for name, rate in spread(rates).items()}


def by_operation(runs: Sequence[Run]) -> dict[str, Any]:
    names = sorted({sample.operation for run in runs for sample in run.samples})
    result = {}
    for name in names:
        only = [Run([s for s in run.samples if s.operation == name], run.seconds) for run in runs]
        result[name] = summary([run for run in only if run.samples])
    return result


def machine() -> dict[str, Any]:
    def shown(*command: str) -> str | None:
        try:
            return subprocess.run(
                command, capture_output=True, text=True, check=True
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return None

    pages = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    return {
        "cpu": shown("sysctl", "-n", "machdep.cpu.brand_string") or platform.processor(),
        "cores": os.cpu_count(),
        "memory_gb": round(pages / 2**30),
        "system": f"{platform.system()} {platform.release()} {platform.machine()}",
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "packages": {
            name: version(name) for name in ("mcp", "pydantic", "sqlalchemy", "uvicorn", "anyio")
        },
        "commit": shown("git", "rev-parse", "HEAD"),
        "last_commit_that_changed_the_product": shown("git", "log", "-1", "--format=%H", "src"),
        "product_has_uncommitted_changes": bool(shown("git", "status", "--porcelain", "src")),
    }
