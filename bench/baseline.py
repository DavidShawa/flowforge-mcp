"""Seeds one dataset, measures everything on it and deletes it again:

    python -m bench.baseline --out docs/bench/baseline.json

At full size this takes about a quarter of an hour. Leave the machine alone meanwhile.

With --dataset and --url it measures the copy of that dataset in PostgreSQL in the same way.
"""

import argparse
import json
import os
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from bench.dataset import (
    Dataset,
    add_postgres_options,
    deleted_afterwards,
    existing_dataset,
    in_postgres,
    refusals_as_exit,
    size_on_disk,
)
from bench.limits import limits_report
from bench.load import (
    CLIENTS,
    MIXED_RUNS,
    MIXED_SECONDS,
    READS,
    SINGLE_ROUNDS,
    SINGLE_RUNS,
    Mode,
    mixed_report,
    single_report,
)
from bench.race import RUNS, race_report
from bench.seed import add_seed_options, make_from, say
from bench.stats import arguments_without_password, database, machine, now

MODES: tuple[Mode, ...] = ("direct", "http")
HOW_TO_READ = [
    "Times are what one caller waited, refused calls included. p99 of fewer than 100 calls is the "
    "slowest one.",
    "direct calls the functions of the tools from threads that share one Store, with transaction, "
    "role check and audit row, but without MCP. It resolves the caller once. serve-http reads the "
    "user from the database again for every call.",
    "http is mcp.Client over Streamable HTTP against one flowforge serve-http process on the same "
    "machine. Its times include the client, which checks every answer against the schema.",
    "An approval counts as one call and includes its confirmation: a preview, then the approval.",
    "answer_bytes is the envelope as JSON. result_bytes is the whole MCP result, which carries the "
    "envelope as text and as structured content.",
    "successful_calls_per_second leaves out refused calls. It is given over the runs.",
    "limits comes from a separate run with a profiler, so its times are not results.",
    "database says what answered the statements and where it ran. Read its caveat before a "
    "comparison with another database.",
    "Caches are warm: with one client, every look-up runs once before the clock starts. The file "
    "fits into memory.",
]


def commands(dataset: Dataset) -> dict[str, str]:
    """The parts in the order in which the baseline runs them, for a dataset that is kept."""
    use = "--dataset DIR --keep" + (" --url URL" if dataset.url else "")
    parts = {"seed": "python -m bench.seed --dir DIR --keep"}
    if dataset.url:
        parts["copy"] = "flowforge copy-to-postgres --from DIR/flowforge.db --to URL"
    for mode in MODES:
        parts[f"single, {mode}"] = (
            f"python -m bench.load --mode {mode} --workload single --runs {SINGLE_RUNS} "
            f"--rounds {SINGLE_ROUNDS} {use}"
        )
    for mode in MODES:
        parts[f"mixed, {mode}"] = (
            f"python -m bench.load --mode {mode} --workload mixed --clients {CLIENTS} "
            f"--reads {READS} --seconds {MIXED_SECONDS:g} --runs {MIXED_RUNS} {use}"
        )
    for mode in MODES:
        parts[f"races, {mode}"] = f"python -m bench.race --mode {mode} --runs {RUNS} {use}"
    parts["limits"] = f"python -m bench.limits {use}"
    return {name: f"uv run {command}" for name, command in parts.items()}


def measure(dataset: Dataset, seed: int) -> dict[str, Any]:
    result: dict[str, Any] = {"single": {}, "mixed": {}, "races": {}}
    for mode in MODES:
        say(f"One client, {mode}")
        result["single"][mode] = single_report(dataset, mode, seed, SINGLE_RUNS, SINGLE_ROUNDS)
    for mode in MODES:
        say(f"{CLIENTS} clients, {mode}")
        result["mixed"][mode] = mixed_report(
            dataset, mode, seed, CLIENTS, READS, MIXED_SECONDS, MIXED_RUNS
        )
    for mode in MODES:
        say(f"Races, {mode}")
        result["races"][mode] = race_report(dataset, mode, RUNS)
    say("Limits")
    result["limits"] = limits_report(dataset, seed, MIXED_SECONDS)
    return result


def bytes_on_disk(dataset: Dataset) -> int:
    if dataset.url is None:
        return sum(size_on_disk(dataset.database))
    with dataset.store().read() as tx:
        size: int = tx.scalars(select(func.pg_database_size(func.current_database()))).one()
        return size


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.baseline", description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--dataset", type=Path, help="a directory that bench.seed kept. By default a new one"
    )
    add_postgres_options(parser)
    add_seed_options(parser)
    options = parser.parse_args()
    began = now()
    clock = time.monotonic()
    load_average = os.getloadavg()[0]
    with refusals_as_exit():
        dataset = existing_dataset(options.dataset) if options.dataset else make_from(options, None)
        with deleted_afterwards(dataset, options.keep):
            dataset = in_postgres(dataset, options)
            seeded = asdict(dataset.manifest)
            where = database(dataset)
            results = measure(dataset, options.seed)
            seeded["bytes_on_disk_after_the_runs"] = bytes_on_disk(dataset)
    report = {
        "began": began,
        "minutes": round((time.monotonic() - clock) / 60, 1),
        "command": f"uv run python -m bench.baseline {arguments_without_password()}",
        "commands_of_the_parts": commands(dataset),
        "how_to_read": HOW_TO_READ,
        "machine": machine() | {"load_average_before": load_average},
        "database": where,
        "dataset": seeded,
        **results,
    }
    options.out.parent.mkdir(parents=True, exist_ok=True)
    options.out.write_text(json.dumps(report, indent=2) + "\n", "utf-8")
    say(f"Wrote {options.out}.")


if __name__ == "__main__":
    main()
