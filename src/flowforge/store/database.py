"""The transactions of the database, and the seed data that every new one gets."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path

from sqlalchemy import URL, Connection, func, insert, select, text
from sqlalchemy.orm import Session

from flowforge.core.directory import Department, Directory, Role, User
from flowforge.seed import DEPARTMENTS, USERS
from flowforge.store.backends import as_one_text, backend_for, rows_from
from flowforge.store.schema import departments, instance_routes, metadata, task_handovers, users
from flowforge.store.texts import add_missing_texts

Tx = Session
BUSY_TIMEOUT_SECONDS = 5.0
# Tables that an older file can lack, and that then say the same as empty ones: no request has been
# handed over or has begun again. Only those that `flowforge verify` reads.
EMPTY_WHEN_MISSING = (task_handovers, instance_routes)


class Store:
    """Owns the database: the path of an SQLite file, or the URL of a PostgreSQL database. All
    datetimes in and out are timezone-aware UTC."""

    def __init__(
        self,
        location: Path | URL,
        busy_timeout: float = BUSY_TIMEOUT_SECONDS,
        *,
        read_only: bool = False,
    ) -> None:
        """`read_only` makes the database refuse every write, and SQLite a file that does not exist.
        It can read a file that an older version made, which initialize() would have to write to."""
        self._read_only = read_only
        self._backend = backend_for(location, busy_timeout, read_only=read_only)

    @property
    def name(self) -> str:
        """Where the data is, for people. Never with a password."""
        return self._backend.name

    def initialize(self) -> None:
        """Create tables and seed data in one transaction. Safe to run from five processes."""
        self._create(anew=False)

    def reset(self) -> None:
        """Drop everything and initialize again, without deleting the file other processes hold."""
        self._create(anew=True)

    def _create(self, *, anew: bool) -> None:
        self._backend.prepare()
        with self._backend.writer.begin() as conn:
            self._backend.create_tables(conn, metadata, anew=anew)
            _add_missing_rows(conn)

    def complete(self, tx: Tx) -> None:
        """What initialize() does, in the transaction of the caller. After rows were added in
        another way, it adds the search texts that are missing, and goes on after their numbers."""
        self._backend.create_tables(tx.connection(), metadata, anew=False)
        _add_missing_rows(tx.connection())

    @contextmanager
    def write(self) -> Iterator[Tx]:
        """Commits on normal exit, rolls back when the block raises.

        On SQLite, this is the only one that writes. On PostgreSQL others write too, and each
        statement sees what they have committed until then. So whatever is read here to be changed
        comes from a function whose name begins with `lock`, which reads it once it has the lock.
        """
        with self._backend.turn(), Session(self._backend.writer) as tx, tx.begin():
            tx.connection()  # a session begins lazily, and SQLite needs its lock from the start
            yield tx

    @contextmanager
    def preview(self) -> Iterator[Tx]:
        """As write(), but always rolls back."""
        with self._backend.turn(), Session(self._backend.writer) as tx:
            tx.connection()
            yield tx

    @contextmanager
    def read(self) -> Iterator[Tx]:
        """Sees one state of the database, whatever is committed meanwhile."""
        with Session(self._backend.reader) as tx:
            if self._read_only:
                self._backend.stand_in_for(tx.connection(), EMPTY_WHEN_MISSING)
            yield tx

    def watch(self) -> AbstractContextManager[Callable[[], bool]]:
        """Yields a function that says whether anyone has committed since its last call. It may say
        so without a reason. The first call says yes."""
        return self._backend.watch()


def _add_missing_rows(conn: Connection) -> None:
    existing = set(conn.scalars(select(departments.c.id)))
    for department in DEPARTMENTS:
        if department.id not in existing:
            conn.execute(insert(departments).values(asdict(department)))
    existing = set(conn.scalars(select(users.c.id)))
    for user in USERS:
        if user.id not in existing:
            conn.execute(insert(users).values(asdict(user) | {"roles": sorted(user.roles)}))
    add_missing_texts(conn)


def database_name(tx: Tx) -> str:
    """The database that carries the data, as people call it."""
    if tx.get_bind().dialect.name == "postgresql":
        # The setting can go on with the name of the build, as in "16.16 (Debian 16.16-1.pgdg13+1)".
        return f"PostgreSQL {str(tx.scalar(text('SHOW server_version'))).split()[0]}"
    return f"SQLite {tx.scalar(select(func.sqlite_version()))}"


_all_users = select(as_one_text(users.c))
_all_departments = select(as_one_text(departments.c))


def load_directory(tx: Tx) -> Directory:
    return _directory(tx.scalars(_all_users).one(), tx.scalars(_all_departments).one())


# Every call reads the rows again and only saves the work of decoding them, so nothing is outdated.
@lru_cache(maxsize=4)
def _directory(all_users: str, all_departments: str) -> Directory:
    return Directory(
        users={
            row["id"]: User(
                row["id"], row["name"], row["department_id"], frozenset(map(Role, row["roles"]))
            )
            for row in rows_from(all_users)
        },
        departments={
            row["id"]: Department(row["id"], row["name"], row["manager_id"])
            for row in rows_from(all_departments)
        },
    )
