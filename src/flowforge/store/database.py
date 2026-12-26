"""The SQLite file: its transactions, and the seed data that every new file gets."""

import json
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path

from sqlalchemy import URL, Connection, ExceptionContext, create_engine, event, func, insert, select
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex, CreateTable

from flowforge.core.directory import Department, Directory, Role, User
from flowforge.seed import DEPARTMENTS, USERS
from flowforge.store.schema import departments, instance_routes, metadata, task_handovers, users
from flowforge.store.texts import add_missing_texts, drop_outdated_texts

Tx = Session
BUSY_TIMEOUT_SECONDS = 5.0
# Tables that an older file can lack, and that then say the same as empty ones: no request has been
# handed over or has begun again. Only those that `flowforge verify` reads.
EMPTY_WHEN_MISSING = (task_handovers, instance_routes)


class StoreBusy(Exception):
    """The write lock was not free within the busy timeout. Nothing was changed."""


class _Turns:
    """One caller at a time, in the order in which they came.

    SQLite does not queue the callers that wait for its write lock. Each one sleeps and tries again,
    so under load one can be unlucky for seconds while others pass it.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._waiting: deque[threading.Event] = deque()
        self._current: threading.Event | None = None

    @contextmanager
    def next(self, timeout: float) -> Iterator[None]:
        called = threading.Event()
        try:
            self._take(called, timeout)
            yield
        finally:
            self._leave(called)

    def _take(self, called: threading.Event, timeout: float) -> None:
        with self._guard:
            if self._current is None:
                self._current = called
                return
            self._waiting.append(called)
        if not called.wait(timeout) and self._current is not called:  # or it was called just now
            raise StoreBusy

    def _leave(self, called: threading.Event) -> None:
        """However far the caller got: an interrupted wait can end before or after its call."""
        with self._guard:
            if self._current is called:
                self._current = self._waiting.popleft() if self._waiting else None
                if self._current is not None:
                    self._current.set()
            elif called in self._waiting:
                self._waiting.remove(called)


class Store:
    """Owns the SQLite file. All datetimes in and out are timezone-aware UTC."""

    def __init__(
        self, path: Path, busy_timeout: float = BUSY_TIMEOUT_SECONDS, *, read_only: bool = False
    ) -> None:
        """`read_only` makes SQLite refuse every write, and a file that does not exist. It can read
        a file that an older version made, which initialize() would have to write to."""
        self._path = path
        self._read_only = read_only
        self._busy_timeout = busy_timeout
        self._engine = create_engine(
            URL.create(
                "sqlite", database=path.absolute().as_uri(), query={"mode": "ro", "uri": "true"}
            )
            if read_only
            else URL.create("sqlite", database=str(path)),
            pool_size=0,  # No limit. The callers have few threads, and none has to wait for a read.
            # isolation_level None stops the driver from issuing its own BEGIN.
            connect_args={"timeout": busy_timeout, "isolation_level": None},
        )
        event.listen(self._engine, "connect", _enforce_foreign_keys)
        event.listen(self._engine, "begin", _begin)
        event.listen(self._engine, "handle_error", _raise_when_busy)
        self._writer = self._engine.execution_options(begin="BEGIN IMMEDIATE")
        self._turns = _Turns()  # of this process. SQLite decides between processes

    def initialize(self) -> None:
        """Create tables and seed data in one transaction. Safe to run from five processes."""
        self._prepare_file()
        with self._writer.begin() as conn:
            _create(conn)

    def reset(self) -> None:
        """Drop everything and initialize again, without deleting the file other processes hold."""
        self._prepare_file()
        with self._writer.begin() as conn:
            metadata.drop_all(conn)
            _create(conn)

    @contextmanager
    def write(self) -> Iterator[Tx]:
        """BEGIN IMMEDIATE. Commits on normal exit, rolls back when the block raises."""
        with self._turns.next(self._busy_timeout), Session(self._writer) as tx, tx.begin():
            tx.connection()  # a session begins lazily, and the lock is needed from the start
            yield tx

    @contextmanager
    def preview(self) -> Iterator[Tx]:
        """BEGIN IMMEDIATE. Always rolls back."""
        with self._turns.next(self._busy_timeout), Session(self._writer) as tx:
            tx.connection()
            yield tx

    @contextmanager
    def read(self) -> Iterator[Tx]:
        with Session(self._engine) as tx:
            if self._read_only:
                _stand_in_for_missing_tables(tx.connection())
            yield tx

    @contextmanager
    def watch(self) -> Iterator[Callable[[], bool]]:
        """Yields a function that says whether anyone has committed since its last call.

        The first call says yes.
        """
        # The counter is relative to one connection, so this one is kept and used for nothing else.
        seen: int | None = None
        with closing(sqlite3.connect(self._path, check_same_thread=False)) as conn:

            def changed() -> bool:
                nonlocal seen
                now: int = conn.execute("PRAGMA data_version").fetchone()[0]
                before, seen = seen, now
                return now != before

            yield changed

    def _prepare_file(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self._busy_timeout
        with closing(self._engine.raw_connection()) as conn:
            while True:
                try:
                    conn.cursor().execute("PRAGMA journal_mode=WAL").fetchall()
                    return
                except sqlite3.OperationalError as error:
                    # SQLite can skip the busy timeout when two connections switch to WAL at once.
                    if not _is_busy(error):
                        raise
                    if time.monotonic() > deadline:
                        raise StoreBusy from error
                    time.sleep(0.01)


def _is_busy(error: BaseException | None) -> bool:
    # Errors that the driver raises itself have no code. The low byte is the primary code.
    code: int = getattr(error, "sqlite_errorcode", 0)
    return code & 0xFF == sqlite3.SQLITE_BUSY


def _raise_when_busy(context: ExceptionContext) -> None:
    if _is_busy(context.original_exception):
        raise StoreBusy from context.original_exception


def _enforce_foreign_keys(connection: sqlite3.Connection, _record: object) -> None:
    connection.execute("PRAGMA foreign_keys=ON")


def _begin(conn: Connection) -> None:
    conn.exec_driver_sql(conn.get_execution_options().get("begin", "BEGIN"))


def _stand_in_for_missing_tables(conn: Connection) -> None:
    """Temporary tables are not in the file, and these end with the transaction."""
    existing = set(conn.exec_driver_sql("SELECT name FROM main.sqlite_schema").scalars())
    for table in EMPTY_WHEN_MISSING:
        if table.name not in existing:
            columns = ", ".join(table.columns.keys())
            conn.exec_driver_sql(f"CREATE TEMP TABLE {table.name} ({columns})")


def _create(conn: Connection) -> None:
    # Not create_all(), which adds no index to a table that exists. The order of the indexes is the
    # same in every file, because SQLite can choose between two equal ones by it.
    for table in metadata.sorted_tables:
        conn.execute(CreateTable(table, if_not_exists=True))
        for index in sorted(table.indexes, key=lambda index: str(index.name)):
            conn.execute(CreateIndex(index, if_not_exists=True))
    existing = set(conn.scalars(select(departments.c.id)))
    for department in DEPARTMENTS:
        if department.id not in existing:
            conn.execute(insert(departments).values(asdict(department)))
    existing = set(conn.scalars(select(users.c.id)))
    for user in USERS:
        if user.id not in existing:
            conn.execute(insert(users).values(asdict(user) | {"roles": sorted(user.roles)}))
    drop_outdated_texts(conn)
    add_missing_texts(conn)


def database_name(tx: Tx) -> str:
    """The database that carries the data, as people call it."""
    return f"SQLite {tx.scalar(select(func.sqlite_version()))}"


_all_users = select(
    func.json_group_array(
        func.json_array(users.c.id, users.c.name, users.c.department_id, func.json(users.c.roles))
    )
)
_all_departments = select(
    func.json_group_array(
        func.json_array(departments.c.id, departments.c.name, departments.c.manager_id)
    )
)


def load_directory(tx: Tx) -> Directory:
    return _directory(tx.scalars(_all_users).one(), tx.scalars(_all_departments).one())


# Every call reads the rows again and only saves the work of decoding them, so nothing is outdated.
@lru_cache(maxsize=4)
def _directory(all_users: str, all_departments: str) -> Directory:
    return Directory(
        users={
            id_: User(id_, name, department_id, frozenset(map(Role, roles)))
            for id_, name, department_id, roles in json.loads(all_users)
        },
        departments={
            id_: Department(id_, name, manager_id)
            for id_, name, manager_id in json.loads(all_departments)
        },
    )
