"""Many threads that never pause: python -m bench.crowd --threads 64 --seconds 35

Each one asks for one request after another, straight from the tools, as fast as it can. The clients
of bench.load wait for their answers in one event loop, which leaves gaps. Here there are none, so a
caller that waits for a connection or for the write lock without being next shows up.
"""

import argparse
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from bench.callers import answer, logged, logging_here
from bench.dataset import Dataset, deleted_afterwards, existing_dataset, refusals_as_exit
from bench.seed import ADMIN, add_seed_options, make_from
from bench.stats import milliseconds, percentile
from flowforge.store import load_directory, newest_instances


def crowd_report(dataset: Dataset, threads: int, seconds: float) -> Any:
    store = dataset.store()
    store.initialize()
    with store.read() as tx:
        admin = load_directory(tx).principal(ADMIN)
        [request], _ = newest_instances(tx, 1)

    def ask(until: float) -> list[tuple[str, float]]:
        calls = []
        while (began := time.perf_counter()) < until:
            result = answer(store, admin, None, "get_instance", {"instance_id": request})
            code = result.error.code if result.error else "ok"
            calls.append((str(code), time.perf_counter() - began))
        return calls

    with logging_here(dataset), ThreadPoolExecutor(threads) as pool:
        began = time.perf_counter()
        done = [pool.submit(ask, began + seconds) for _ in range(threads)]
        calls = [call for one in done for call in one.result()]
        elapsed = time.perf_counter() - began
    waited = [time_ for _, time_ in calls]
    return {
        "threads": threads,
        "seconds": round(elapsed, 1),
        "calls_per_second": round(len(calls) / elapsed),
        "median_ms": milliseconds(percentile(waited, 0.5)),
        "p99_ms": milliseconds(percentile(waited, 0.99)),
        "max_ms": milliseconds(max(waited)),
        "by_code": dict(Counter(code for code, _ in calls)),
        "logged": logged(dataset),
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.crowd", description=__doc__)
    parser.add_argument("--threads", type=int, default=64)
    parser.add_argument("--seconds", type=float, default=35, help="a connection was awaited for 30")
    parser.add_argument(
        "--dataset", type=Path, help="a directory that bench.seed kept. By default a new one"
    )
    add_seed_options(parser)
    options = parser.parse_args()
    with refusals_as_exit():
        dataset = existing_dataset(options.dataset) if options.dataset else make_from(options, None)
        with deleted_afterwards(dataset, options.keep):
            print(json.dumps(crowd_report(dataset, options.threads, options.seconds), indent=2))


if __name__ == "__main__":
    main()
