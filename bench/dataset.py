"""Where a dataset lives, how big it may get, and that nothing else is ever written or deleted."""

import argparse
import json
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from sqlalchemy import URL

from flowforge.__main__ import postgres_url
from flowforge.store import Store, newest_instances

ROOT = Path(__file__).resolve().parent.parent
DATABASE = "flowforge.db"
MANIFEST = "bench-dataset.json"
GIGABYTE = 1_000_000_000
DEFAULT_CAP_GB = 5.0
MOST_OF_THE_FREE_SPACE = 0.10


class Refused(Exception):
    """The tool stops before it writes anything. The message says what to do instead."""


@dataclass(frozen=True)
class Manifest:
    """Written by the seed tool. Only a directory that has one is ever loaded or deleted."""

    seed: int
    scale: float
    employees: int
    requests: int
    audit_rows: int
    statuses: dict[str, int]
    bytes_on_disk: int
    projected_bytes: int
    seconds_to_seed: float


@dataclass(frozen=True)
class VirtualMachine:
    """Of a database that does not run on the machine of the server itself."""

    cores: int
    memory_gb: int


@dataclass(frozen=True)
class Dataset:
    directory: Path
    url: URL | None = None  # of its copy in PostgreSQL, which is then used instead of the file
    virtual_machine: VirtualMachine | None = None  # in which PostgreSQL runs

    @property
    def database(self) -> Path:
        return self.directory / DATABASE

    @property
    def manifest(self) -> Manifest:
        return Manifest(**json.loads((self.directory / MANIFEST).read_text("utf-8")))

    def write_manifest(self, manifest: Manifest) -> None:
        text = json.dumps(asdict(manifest), indent=2) + "\n"
        (self.directory / MANIFEST).write_text(text, "utf-8")

    def store(self) -> Store:
        return Store(self.url or self.database)

    def environment(self) -> dict[str, str]:
        """What makes a server use this database, whatever the shell names."""
        url = self.url.render_as_string(hide_password=False) if self.url else ""
        return {"FLOWFORGE_DB": str(self.database), "FLOWFORGE_DATABASE_URL": url}


def _main_checkout() -> Path | None:
    """A worktree has its own root, but the database of the owner is in the main checkout."""
    try:
        answer = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return Path(answer.stdout.strip()).resolve().parent


def check_target(directory: Path) -> Dataset:
    """Raises Refused for the database of the owner and for any place inside a git checkout."""
    dataset = Dataset(directory.expanduser().resolve())
    database = dataset.database.resolve()  # the file itself can be a link too
    for root in {ROOT, _main_checkout() or ROOT}:
        owned = root / DATABASE
        if database == owned or (owned.exists() and database.exists() and database.samefile(owned)):
            raise Refused(
                f"{owned} is the demo database of the owner. The load tests write to their target "
                "and delete it. Leave out the directory to get a new one in the temp directory."
            )
    for place in (dataset.directory, database.parent):
        for parent in (place, *place.parents):
            if (parent / ".git").exists():
                raise Refused(
                    f"{place} is inside the git checkout {parent}, and a dataset can take "
                    "gigabytes. Choose a directory outside of it, or leave it out to get a new one "
                    "in the temp directory."
                )
    return dataset


def new_dataset(directory: Path | None) -> Dataset:
    """An empty place for a dataset."""
    if directory is None:
        return check_target(Path(tempfile.mkdtemp(prefix="flowforge-bench-")))
    dataset = check_target(directory)
    if dataset.directory.exists() and any(dataset.directory.iterdir()):
        raise Refused(f"{dataset.directory} is not empty. Choose a new directory.")
    dataset.directory.mkdir(parents=True, exist_ok=True)
    return dataset


def existing_dataset(directory: Path) -> Dataset:
    dataset = check_target(directory)
    if not (dataset.directory / MANIFEST).is_file():
        raise Refused(
            f"{dataset.directory} has no {MANIFEST}, so bench.seed did not make it. The load tests "
            "write to a dataset and delete it, so they take no other database."
        )
    return dataset


def database_url(written: str) -> URL:
    """The type of an option --url."""
    return postgres_url(written, "--url")


def add_postgres_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--url",
        type=database_url,
        help="use the copy of --dataset that flowforge copy-to-postgres made in this database. The "
        "load tests write to it",
    )
    parser.add_argument("--vm-cores", type=int, help="of the virtual machine of PostgreSQL")
    parser.add_argument("--vm-memory-gb", type=int, help="of the virtual machine of PostgreSQL")


def in_postgres(dataset: Dataset, options: argparse.Namespace) -> Dataset:
    """The dataset itself, or with --url its copy there."""
    if options.url is None:
        return dataset
    if options.dataset is None:
        raise Refused("--url needs --dataset, the directory from which that database was copied.")
    if (options.vm_cores is None) != (options.vm_memory_gb is None):
        raise Refused("--vm-cores and --vm-memory-gb belong together.")
    machine = VirtualMachine(options.vm_cores, options.vm_memory_gb) if options.vm_cores else None
    copy = replace(dataset, url=options.url, virtual_machine=machine)
    with copy.store().read() as tx:
        _, stored = newest_instances(tx, 1)
    if stored < dataset.manifest.requests:
        raise Refused(
            f"{copy.store().name} has {stored} requests, and the dataset has "
            f"{dataset.manifest.requests}. Copy it there first: flowforge copy-to-postgres "
            f"--from {dataset.database} --to URL"
        )
    return copy


def delete(dataset: Dataset) -> None:
    shutil.rmtree(existing_dataset(dataset.directory).directory)


def size_on_disk(database: Path) -> tuple[int, int]:
    """Bytes of the database file, and of its write-ahead log with the index of that."""
    main, *beside = [
        path.stat().st_size if path.exists() else 0
        for path in (database, *(Path(f"{database}{end}") for end in ("-wal", "-shm")))
    ]
    return main, sum(beside)


def checkpoint(database: Path) -> None:
    """Move the write-ahead log into the database file and empty it."""
    with closing(sqlite3.connect(database, timeout=30)) as conn:
        busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy:
        raise RuntimeError(f"{database} is still in use, so its log could not be emptied")


def check_projection(projected: int, free: int, cap: int) -> None:
    """Raises Refused when a full dataset would take too much of the disk."""
    needs = f"The full dataset would take about {gigabytes(projected)}"
    if projected > cap:
        raise Refused(
            f"{needs}, and the cap is {gigabytes(cap)}. Pass a smaller --scale, or a higher "
            "--max-gb if that much is fine."
        )
    if projected > free * MOST_OF_THE_FREE_SPACE:
        raise Refused(
            f"{needs}, which is more than {MOST_OF_THE_FREE_SPACE:.0%} of the {gigabytes(free)} "
            "that are free on that volume. Pass a smaller --scale, or a --dir on another volume."
        )


def gigabytes(size: int) -> str:
    return f"{size / GIGABYTE:.2f} GB"


@contextmanager
def refusals_as_exit() -> Iterator[None]:
    """For the commands. A kill unwinds like Ctrl-C, so that the dataset is still deleted."""

    def stop(number: int, _frame: object) -> None:
        sys.exit(128 + number)

    signal.signal(signal.SIGTERM, stop)
    try:
        yield
    except Refused as refusal:
        sys.exit(f"bench: {refusal}")


@contextmanager
def deleted_afterwards(dataset: Dataset, keep: bool) -> Iterator[Dataset]:
    """Empties the log of the dataset and deletes it when the block ends, however it ends."""
    try:
        yield dataset
    finally:
        if keep:
            checkpoint(dataset.database)
            print(f"Kept {dataset.directory}. Delete it when you are done.", file=sys.stderr)
        else:
            shutil.rmtree(dataset.directory)
            print(f"Deleted {dataset.directory}.", file=sys.stderr)
