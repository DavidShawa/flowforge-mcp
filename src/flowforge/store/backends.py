"""SQLite and PostgreSQL: everything in which the two differ. The rest of store/ is for both.

SQLite has one writer at a time. PostgreSQL has many, so a transaction there locks what it is about
to change, before its first look at it. Every transaction locks in this order, so that no two can
wait for each other: an idempotency key, a process, a request, the use of the outbox. The sign-ins
have a lock of their own and touch none of these.
"""

import json
import math
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from functools import cache, partial
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import (
    JSON,
    URL,
    BigInteger,
    Boolean,
    ColumnElement,
    Connection,
    Engine,
    ExceptionContext,
    Integer,
    MetaData,
    Select,
    String,
    Table,
    TextClause,
    create_engine,
    event,
    func,
    literal_column,
    or_,
    select,
    text,
    union,
)
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.sql.functions import FunctionElement

POSTGRES_DRIVER = "postgresql+psycopg"
SURVIVES_RESET = "survives_reset"


class StoreBusy(Exception):
    """A lock was not free within the busy timeout. Nothing was changed."""


class Backend(Protocol):
    name: str  # for people. It never has a password in it
    reader: Engine  # its transactions see one state of the database, and cannot change it
    writer: Engine

    def turn(self) -> AbstractContextManager[None]:
        """Around every transaction of the writer."""

    def prepare(self) -> None:
        """Before the tables are created."""

    def create_tables(self, conn: Connection, metadata: MetaData, *, anew: bool) -> None:
        """Those that are missing, and their indexes. Safe to run from five processes at once.

        `anew` drops them first, but for those with SURVIVES_RESET in their `info`.
        """

    def stand_in_for(self, conn: Connection, tables: tuple[Table, ...]) -> None:
        """Lets a read-only transaction read these as empty when an older version made the file."""

    def watch(self) -> AbstractContextManager[Callable[[], bool]]:
        """Yields a function that says whether anyone has committed since its last call. It may say
        so without a reason. The first call says yes."""


# --- SQLite ---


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


class SqliteBackend:
    def __init__(self, path: Path, busy_timeout: float, *, read_only: bool) -> None:
        self.name = str(path)
        self._path = path
        self._busy_timeout = busy_timeout
        self.reader: Engine = create_engine(
            URL.create(
                "sqlite", database=path.absolute().as_uri(), query={"mode": "ro", "uri": "true"}
            )
            if read_only
            else URL.create("sqlite", database=str(path)),
            pool_size=0,  # No limit. The callers have few threads, and none has to wait for a read.
            # isolation_level None stops the driver from issuing its own BEGIN.
            connect_args={"timeout": busy_timeout, "isolation_level": None},
        )
        event.listen(self.reader, "connect", _enforce_foreign_keys)
        event.listen(self.reader, "begin", _begin)
        event.listen(self.reader, "handle_error", partial(_raise_when, _is_locked))
        self.writer: Engine = self.reader.execution_options(begin="BEGIN IMMEDIATE")
        self._turns = _Turns()  # of this process. SQLite decides between processes

    def turn(self) -> AbstractContextManager[None]:
        return self._turns.next(self._busy_timeout)

    def prepare(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self._busy_timeout
        with closing(self.reader.raw_connection()) as conn:
            while True:
                try:
                    conn.cursor().execute("PRAGMA journal_mode=WAL").fetchall()
                    return
                except sqlite3.OperationalError as error:
                    # SQLite can skip the busy timeout when two connections switch to WAL at once.
                    if not _is_locked(error):
                        raise
                    if time.monotonic() > deadline:
                        raise StoreBusy from error
                    time.sleep(0.01)

    def create_tables(self, conn: Connection, metadata: MetaData, *, anew: bool) -> None:
        if anew:
            _drop_all(conn, metadata)
        # Not create_all(), which adds no index to a table that exists. The order of the indexes is
        # the same in every file, because SQLite can choose between two equal ones by it.
        for table in metadata.sorted_tables:
            conn.execute(CreateTable(table, if_not_exists=True))
            for index in sorted(table.indexes, key=lambda index: str(index.name)):
                conn.execute(CreateIndex(index, if_not_exists=True))
        # A process that still runs older code changes a form and not its text. From now on that
        # text is dropped, so that add_missing_texts() finds it at the next start.
        conn.exec_driver_sql(
            "CREATE TRIGGER IF NOT EXISTS drop_outdated_text AFTER UPDATE OF form ON instances "
            "WHEN new.form IS NOT old.form "
            "BEGIN DELETE FROM instance_texts WHERE instance_id = new.id; END"
        )

    def stand_in_for(self, conn: Connection, tables: tuple[Table, ...]) -> None:
        """Temporary tables are not in the file, and these end with the transaction."""
        existing = set(conn.exec_driver_sql("SELECT name FROM main.sqlite_schema").scalars())
        for table in tables:
            if table.name not in existing:
                columns = ", ".join(table.columns.keys())
                conn.exec_driver_sql(f"CREATE TEMP TABLE {table.name} ({columns})")

    @contextmanager
    def watch(self) -> Iterator[Callable[[], bool]]:
        # The counter is relative to one connection, so this one is kept and used for nothing else.
        with closing(sqlite3.connect(self._path, check_same_thread=False)) as conn:
            yield _differs(lambda: conn.execute("PRAGMA data_version").fetchone()[0])


def _is_locked(error: BaseException | None) -> bool:
    # Errors that the driver raises itself have no code. The low byte is the primary code.
    code: int = getattr(error, "sqlite_errorcode", 0)
    return code & 0xFF == sqlite3.SQLITE_BUSY


def _enforce_foreign_keys(connection: sqlite3.Connection, _record: object) -> None:
    connection.execute("PRAGMA foreign_keys=ON")


def _begin(conn: Connection) -> None:
    conn.exec_driver_sql(conn.get_execution_options().get("begin", "BEGIN"))


# --- PostgreSQL ---

LOCK_NOT_AVAILABLE, DEADLOCK, SERIALIZATION_FAILURE = "55P03", "40P01", "40001"
# Only as the server says it in English. In another language it stays an unexpected error.
NO_CONNECTION_LEFT = re.compile(
    "FATAL: +(sorry, too many clients|too many connections|remaining connection slots)"
)
# PostgreSQL refuses a NUL in a text, so these two stand for it. The first one is in no text that
# people exchange. A text that has it all the same gets it twice.
NUL, MARK, NUL_AFTER_MARK = "\0", "\uffff", "\ufffe"
STAND_INS = {NUL: MARK + NUL_AFTER_MARK, MARK: MARK + MARK}
STOOD_FOR = {stand_in: character for character, stand_in in STAND_INS.items()}
STAND_IN = re.compile("|".join(STOOD_FOR))
# For a regular expression of PostgreSQL. In ASCII, because the driver replaces a MARK in it.
CHARACTERS_BEFORE = r"^(?:[^\uFFFF]|\uFFFF[\uFFFF\uFFFE])*"
# The same in the escapes of JSON. What comes last keeps an escaped backslash together.
JSON_REPLACED = re.compile(r"\\u0000|\\uffff|\\.")
JSON_STAND_IN = re.compile(r"\\uffff\\ufffe|\\uffff\\uffff|\\.")
REQUEST_NUMBERS = "request_numbers"  # the sequence
NEWEST_REQUEST = (
    "SELECT CAST(substr(id, 5) AS BIGINT) FROM instances ORDER BY length(id) DESC, id DESC LIMIT 1"
)
EXISTING = (
    "SELECT relname FROM pg_class JOIN pg_namespace ON pg_namespace.oid = relnamespace "
    "WHERE nspname = current_schema()"
)
CONTINUE_AFTER = (
    "SELECT setval('{sequence}', newest) FROM (SELECT ({number}) AS newest) AS copied "
    "WHERE newest > coalesce(pg_sequence_last_value('{sequence}'), 0)"
)
# Which transaction wrote each row of the log, for `committed_after`. It is no part of schema.py,
# because SQLite has no use for it. Rows from before the column count as written by the transaction
# that adds it.
WRITERS_INDEX = "audit_log_by_transaction"
ADD_WRITERS = (
    "ALTER TABLE audit_log ADD COLUMN transaction_id xid8 NOT NULL DEFAULT pg_current_xact_id()",
    f"CREATE INDEX {WRITERS_INDEX} ON audit_log (transaction_id)",
)
# A dump that was restored on another server has numbers that this one has not reached. Its rows
# would look as if they were yet to come.
ADOPT_ROWS = (
    "UPDATE audit_log SET transaction_id = pg_current_xact_id() "
    "WHERE transaction_id >= pg_snapshot_xmax(pg_current_snapshot()) "
    "AND transaction_id IS DISTINCT FROM pg_current_xact_id_if_assigned()"  # those of a copy
)
# What `pg_current_snapshot()` looks like: the oldest open transaction, the next one, the open ones.
SNAPSHOT = re.compile(r"[1-9][0-9]*:[1-9][0-9]*:([1-9][0-9]*(,[1-9][0-9]*)*)?")
ASK_AGAIN_AFTER_MS = 250  # how long one turn of `_wait_for_rows` is
MOST_ROWS_SINCE = 2_000  # that someone who names a state of the log can make a read look at
# The first of the two keys of each advisory lock says what it is for.
CREATING, KEYS, SIGN_INS, OUTBOX_USE = 1, 2, 3, 4


# What may be shown of what the driver is given. The driver takes some texts apart again: a database
# name with a "=" or a "://" in it is a whole address, which can have a password. None of these
# characters is allowed here.
PLAIN = {
    "host": re.compile(r"[\w.-]+|[0-9A-Fa-f:.]+|/[\w./-]+"),  # a name, IPv6, or where the socket is
    "port": re.compile(r"[0-9]{1,5}"),
    "dbname": re.compile(r"[\w$.-]+"),
}


def shown_address(url: URL) -> str:
    """The server and the database that the driver connects to, for people. Raises ValueError when
    one of these is not a single plain value, because then it could have a password in it."""
    _, given = url.get_dialect()().create_connect_args(url)
    given["host"] = given.get("hostaddr") or given.get("host")
    plain = {}
    for part, allowed in PLAIN.items():
        value = given.get(part)
        # A part that was given twice is a tuple, and that never matches.
        if value is not None and not allowed.fullmatch(str(value)):
            raise ValueError(f"the {part} of a PostgreSQL address has to be one plain value")
        plain[part] = value
    if plain["dbname"] is None:
        raise ValueError("a PostgreSQL address needs the name of a database")
    host, port = plain["host"] or "", plain["port"]
    if ":" in host:
        host = f"[{host}]"
    return f"postgresql://{host}{f':{port}' if port else ''}/{plain['dbname']}"


class PostgresBackend:
    def __init__(self, url: URL, busy_timeout: float, *, read_only: bool) -> None:
        self.name = shown_address(url)
        self._lock_timeout_ms = max(1, round(busy_timeout * 1000))  # 0 would wait forever
        engine = create_engine(
            url,
            execution_options={"lock_timeout_ms": self._lock_timeout_ms},
            pool_size=0,  # as for SQLite
            json_serializer=_json_with_stand_ins,
            json_deserializer=_json_without_stand_ins,
        )
        event.listen(engine, "connect", self._set_up)
        event.listen(engine, "handle_error", partial(_raise_when, _is_contended))
        self.reader: Engine = engine.execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )
        # Each statement sees what is committed when it starts. So once a transaction has its lock,
        # it reads what the one before has left.
        self.writer: Engine = (
            self.reader if read_only else engine.execution_options(isolation_level="READ COMMITTED")
        )
        self._looker = engine.execution_options(isolation_level="AUTOCOMMIT")

    def _set_up(self, connection: Any, _record: object) -> None:
        dumper, loader = _adapters()
        connection.adapters.register_dumper(str, dumper)
        for type_ in ("text", "varchar"):
            connection.adapters.register_loader(type_, loader)
        connection.execute(f"SET lock_timeout = {self._lock_timeout_ms}")
        connection.commit()

    def turn(self) -> AbstractContextManager[None]:
        return nullcontext()  # PostgreSQL queues those who wait for a lock

    def prepare(self) -> None:
        pass

    def create_tables(self, conn: Connection, metadata: MetaData, *, anew: bool) -> None:
        # IF NOT EXISTS is not safe against another transaction that creates the same.
        schema = func.hashtext(func.current_schema())
        conn.execute(select(func.pg_advisory_xact_lock(CREATING, schema)))
        there = set(conn.scalars(text(EXISTING)))
        if anew:
            self._lock_tables(conn, sorted(metadata.tables.keys() & there))
            _drop_all(conn, metadata)
            there = set()
        if not metadata.tables.keys() <= there:
            metadata.create_all(conn)
        for table in metadata.sorted_tables:
            for index in table.indexes:  # create_all() adds none to a table that exists
                if table.name in there and index.name not in there:
                    conn.execute(CreateIndex(index))
        if WRITERS_INDEX in there:
            conn.execute(text(ADOPT_ROWS))
        else:
            for statement in ADD_WRITERS:
                conn.execute(text(statement))
        # Rows that were copied into the database did not take their numbers from its sequences.
        # Without such rows this does nothing, because none is above the last number that was given.
        newest = {REQUEST_NUMBERS: NEWEST_REQUEST}
        for table in metadata.sorted_tables:
            if table.autoincrement_column is not None:
                newest[f"{table.name}_id_seq"] = f"SELECT max(id) FROM {table.name}"
        for sequence, number in newest.items():
            conn.execute(text(CONTINUE_AFTER.format(sequence=sequence, number=number)))

    def _lock_tables(self, conn: Connection, names: list[str]) -> None:
        """All at the same moment or none, because waiting for one table while holding another ends
        in a deadlock with whoever reads both."""
        deadline = time.monotonic() + self._lock_timeout_ms / 1000
        while names:
            try:
                with conn.begin_nested():
                    conn.execute(text(f"LOCK TABLE {', '.join(names)} NOWAIT"))
                return
            except StoreBusy:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.01)

    def stand_in_for(self, conn: Connection, tables: tuple[Table, ...]) -> None:
        pass  # no older version ever wrote to PostgreSQL

    @contextmanager
    def watch(self) -> Iterator[Callable[[], bool]]:
        """The snapshot lists the transactions that are not finished, so every commit changes it.

        So does every rollback, and what happens in another database of the same server. NOTIFY
        would tell only of commits here, but it makes all commits of the server wait in one line.
        """

        def snapshot() -> object:
            with self._looker.connect() as conn:  # a new one, when the server was restarted
                return conn.scalar(text("SELECT CAST(pg_current_snapshot() AS text)"))

        yield _differs(snapshot)


@cache
def _adapters() -> tuple[type, type]:
    """Of texts, from Python and back."""
    # Here, because it is only installed with the extra `postgres`.
    from psycopg.types.string import StrDumperUnknown, TextLoader

    class Dumper(StrDumperUnknown):
        def dump(self, obj: str) -> Any:
            return super().dump(_with_stand_ins(obj))

    class Loader(TextLoader):
        def load(self, data: Any) -> Any:
            found = super().load(data)
            return _without_stand_ins(found) if isinstance(found, str) else found

    return Dumper, Loader


def _with_stand_ins(text: str) -> str:
    return text.replace(MARK, STAND_INS[MARK]).replace(NUL, STAND_INS[NUL])


def _without_stand_ins(stored: str) -> str:
    if MARK not in stored:
        return stored
    return STAND_IN.sub(lambda found: STOOD_FOR[found[0]], stored)


def _is_contended(error: BaseException | None) -> bool:
    code = getattr(error, "sqlstate", None)
    if code is None:  # as for every error before there is a connection
        return NO_CONNECTION_LEFT.search(str(error)) is not None
    return code in (LOCK_NOT_AVAILABLE, DEADLOCK, SERIALIZATION_FAILURE)


def _json_with_stand_ins(value: object) -> str:
    """PostgreSQL stores a \\u0000, but then refuses to read any part of that value."""
    written = json.dumps(value)
    if r"\u0000" not in written and r"\uffff" not in written:
        return written
    return JSON_REPLACED.sub(lambda found: _ESCAPED.get(found[0], found[0]), written)


def _json_without_stand_ins(stored: str | bytes) -> Any:
    written = stored if isinstance(stored, str) else stored.decode()
    if r"\uffff" in written:
        written = JSON_STAND_IN.sub(lambda found: _UNESCAPED.get(found[0], found[0]), written)
    return json.loads(written)


_ESCAPED = {
    json.dumps(character)[1:-1]: json.dumps(stand_in)[1:-1]
    for character, stand_in in STAND_INS.items()
}
_UNESCAPED = {stand_in: character for character, stand_in in _ESCAPED.items()}


# --- Both ---


def backend_for(location: Path | URL, busy_timeout: float, *, read_only: bool) -> Backend:
    if isinstance(location, URL):
        return PostgresBackend(location, busy_timeout, read_only=read_only)
    return SqliteBackend(location, busy_timeout, read_only=read_only)


def _drop_all(conn: Connection, metadata: MetaData) -> None:
    tables = [table for table in metadata.sorted_tables if SURVIVES_RESET not in table.info]
    metadata.drop_all(conn, tables=tables)


def _raise_when(is_busy: Callable[[BaseException | None], bool], context: ExceptionContext) -> None:
    if is_busy(context.original_exception):
        raise StoreBusy from context.original_exception


def _differs(look: Callable[[], object]) -> Callable[[], bool]:
    seen: object = None

    def changed() -> bool:
        nonlocal seen
        before, seen = seen, look()
        return seen != before

    return changed


def _is_postgres(tx: Session) -> bool:
    return tx.get_bind().dialect.name == "postgresql"


def lock_rows(
    tx: Session, rows: Select[Any], table: Table, needless: Callable[[], bool] | None = None
) -> bool:
    """Until the transaction ends, nobody else can lock or change these rows of the table.

    False when there were none. Then nothing is locked, and the next statement can find one that was
    committed meanwhile, so the caller must not look again. Always true on SQLite, where the
    transaction already is the only one that writes, and whatever it reads next is final.

    Rows that refer to them can still be added, so a publication does not hold up those who start a
    request.

    `needless` says whether what others have committed makes the lock useless to the caller. Whoever
    waits asks it again and again, and also gets False once it does. PostgreSQL gives the lock to
    one after the other. Without this, the last of many callers would learn what the first one has
    done only after everyone in between has had the lock for nothing.
    """
    if not _is_postgres(tx):
        return True
    if needless is None:
        return _found(tx, rows.with_for_update(of=table, key_share=True))
    free = rows.with_for_update(of=table, key_share=True, skip_locked=True)
    return _found(tx, free) or _wait_for_rows(tx, rows, table, needless)


def _found(tx: Session, rows: Select[Any]) -> bool:
    return tx.execute(rows).first() is not None


def _wait_for_rows(
    tx: Session, rows: Select[Any], table: Table, needless: Callable[[], bool]
) -> bool:
    """Waits as long as any other statement would, in short turns. After each one the caller is
    again the last in the line, but the line moves as fast as before."""
    limit: int = tx.connection().get_execution_options()["lock_timeout_ms"]
    deadline = time.monotonic() + limit / 1000
    while not needless():
        left = math.ceil((deadline - time.monotonic()) * 1000)
        if left <= 0:
            raise StoreBusy
        try:
            with tx.begin_nested():  # an error ends the transaction, or only what is in here
                tx.execute(text(f"SET LOCAL lock_timeout = {min(left, ASK_AGAIN_AFTER_MS)}"))
                found = _found(tx, rows.with_for_update(of=table, key_share=True))
                tx.execute(text(f"SET LOCAL lock_timeout = {limit}"))
                return found
        except StoreBusy:
            continue
    return False


def only_free(tx: Session, rows: Select[Any], table: Table) -> Select[Any]:
    """The same query, but it locks the rows that it finds, and passes over those that another
    transaction has locked. On SQLite there is no other transaction that writes."""
    return rows.with_for_update(of=table, skip_locked=True) if _is_postgres(tx) else rows


def lock_key(tx: Session, user_id: str, key: str) -> None:
    """As lock_rows, for an idempotency key that has no row yet."""
    if _is_postgres(tx):
        tx.execute(
            select(func.pg_advisory_xact_lock(KEYS, func.hashtext(json.dumps([user_id, key]))))
        )


def lock_sign_ins(tx: Session) -> None:
    """One transaction at a time changes passwords, clients, sign-ins and their tokens. They are
    rare, and each one depends on rows that another could be adding."""
    if _is_postgres(tx):
        tx.execute(select(func.pg_advisory_xact_lock(SIGN_INS, 0)))


def lock_outbox_use(tx: Session, *, shared: bool) -> bool:
    """Those who write a notification and no message share this lock, and whoever begins to use the
    outbox waits for them. So nobody can miss that it has begun. False on SQLite, where nobody else
    can have begun since the transaction did."""
    if not _is_postgres(tx):
        return False
    lock = func.pg_advisory_xact_lock_shared if shared else func.pg_advisory_xact_lock
    tx.execute(select(lock(OUTBOX_USE, 0)))
    return True


def leaves_gaps(tx: Session) -> bool:
    """Whether row numbers can be missing. PostgreSQL gives one at the insert and never again, so a
    transaction that rolls back uses it up, and one that commits late fills it in late. SQLite
    counts on from the last row, and has one writer."""
    return _is_postgres(tx)


def committed_now(tx: Session) -> str:
    """The transactions whose rows this one can see, for `committed_after`. On SQLite that is empty,
    because there the ids of the log have the order of the commits."""
    if not _is_postgres(tx):
        return ""
    return str(tx.scalar(text("SELECT CAST(pg_current_snapshot() AS text)")))


def was_committed_lately(tx: Session, state: str) -> bool:
    """Whether `committed_now` can have returned this before, on this server, and `committed_after`
    is quick with it. Takes any text."""
    if not _is_postgres(tx):
        return state == ""
    if not SNAPSHOT.fullmatch(state) or not tx.scalar(
        text("SELECT pg_input_is_valid(:state, 'pg_snapshot')"), {"state": state}
    ):
        return False
    is_past = text(
        "SELECT pg_snapshot_xmax(CAST(:state AS pg_snapshot)) "
        "<= pg_snapshot_xmax(pg_current_snapshot())"
    )
    if not tx.scalar(is_past, {"state": state}):
        return False
    # Anyone can name a state with an old transaction in it, and then each row since that one has to
    # be looked at. This looks at no more than the limit.
    one_too_many = text(
        "SELECT 1 FROM audit_log WHERE transaction_id >= CAST(:oldest_open AS xid8) "
        "ORDER BY transaction_id OFFSET :most LIMIT 1"
    )
    looked_at = {"oldest_open": _oldest_open(state), "most": MOST_ROWS_SINCE}
    return tx.scalar(one_too_many, looked_at) is None


def _oldest_open(state: str) -> str:
    return state.partition(":")[0]


def committed_after(newest_id: int, state: str) -> ColumnElement[bool] | TextClause:
    """Rows of the log that were not there when `newest_id` was the highest id and `committed_now`
    returned `state`.

    PostgreSQL gives an id at the insert, so a row can appear after others with a higher one. What
    decides is whether the transaction that wrote it had ended.
    """
    if not state:
        return literal_column("audit_log.id") > newest_id
    # The first condition follows from the second, and is the one that an index can answer.
    return text(
        "audit_log.transaction_id >= CAST(:oldest_open AS xid8) AND NOT "
        "pg_visible_in_snapshot(audit_log.transaction_id, CAST(:state AS pg_snapshot))"
    ).bindparams(oldest_open=_oldest_open(state), state=state)


def in_order_of_writing(tx: Session) -> ColumnElement[int]:
    """To read the first rows of `committed_after`. By their ids, PostgreSQL would look for them
    from the start of the log."""
    return literal_column("audit_log.transaction_id" if _is_postgres(tx) else "audit_log.id")


def insert_if_new(tx: Session, table: Table, **values: Any) -> bool:
    """Whether it was new. Waits for another transaction that is adding a row with the same key."""
    key = list(table.primary_key)
    added = _insert(tx, table, values).on_conflict_do_nothing(index_elements=key).returning(*key)
    return tx.execute(added).first() is not None


def upsert(tx: Session, table: Table, **values: Any) -> None:
    """Writes nothing when the row is there and has these values."""
    row = _insert(tx, table, values)
    new = {column.name: row.excluded[column.name] for column in table.c if not column.primary_key}
    tx.execute(
        row.on_conflict_do_update(
            index_elements=list(table.primary_key),
            set_=new,
            where=or_(*(table.c[name] != value for name, value in new.items())),
        )
    )


def _insert(tx: Session, table: Table, values: dict[str, Any]) -> postgresql.Insert | sqlite.Insert:
    """The same on both, but only their own kinds of INSERT know ON CONFLICT."""
    insert = postgresql.insert if _is_postgres(tx) else sqlite.insert
    return insert(table).values(values)


# --- Columns ---


# PostgreSQL would sort by the language of the database. SQLite compares byte by byte.
Text = String().with_variant(postgresql.VARCHAR(collation="C"), "postgresql")
RowNumber = Integer().with_variant(BigInteger(), "postgresql")  # SQLite has 64 bits anyway


# --- Expressions. Each has one compiler for SQLite and one for PostgreSQL. ---


class _Expression(FunctionElement[Any]):
    pass


class unindexed(_Expression):
    """The same value, but SQLite does not look it up in an index. For a condition that should only
    filter what a better index has found. PostgreSQL has statistics, and chooses by itself."""

    type = String()


class _contains(_Expression):
    type = Boolean()


def is_or_in(
    tx: Session, table: Table, where: ColumnElement[bool], *ids: Select[Any]
) -> ColumnElement[bool]:
    """Whether this holds for the row, or one of the queries finds its id. SQLite looks up each part
    of an OR. PostgreSQL reads the whole table for an OR with a query in it, and starts from what
    they find when they are one query."""
    if _is_postgres(tx):
        rows = select(table.c.id).where(where).correlate(None)
        return table.c.id.in_(union(rows, *ids))
    return or_(where, *(table.c.id.in_(query) for query in ids))


def contains(tx: Session, text: ColumnElement[str], part: str) -> ColumnElement[bool]:
    """Whether the text has this part in it.

    PostgreSQL has the stand-ins in both. The end of one stand-in and the beginning of the next can
    look like a third character. So for a part with such a character, the search goes over the
    stored text one whole character after the other.
    """
    if _is_postgres(tx) and not {NUL, MARK, NUL_AFTER_MARK}.isdisjoint(part):
        return text.regexp_match(CHARACTERS_BEFORE + re.escape(part))
    return _contains(text, part)


class any_case(_Expression):
    """A target in the audit log, to look it up whatever its case. A caller can type any text there.
    PostgreSQL refuses a long one in an index, so it only gets a part that is longer than an id."""

    type = String()


class as_rows(_Expression):
    """The elements of a JSON array of texts, which is one parameter, as rows with a `value`.

    PostgreSQL expects a hundred rows from a function, and reads some tables from the start to the
    end for so many. From an array it expects ten, and looks in their indexes."""

    type = String()


class _json_objects(_Expression):
    type = String()


class _decoded(_Expression):
    """A JSON column, as a part of a larger JSON value."""

    type = String()


def as_one_text(columns: Iterable[ColumnElement[Any]]) -> ColumnElement[str]:
    """All rows as one JSON text, in no order: an array with an object for each. For columns of
    texts, whole numbers and JSON. Read it with `rows_from`.

    Python lets go of its global lock for every row that it fetches. While other threads work, it
    then waits to get the lock back, thousands of times for a long list. This fetches one row.
    """
    named: list[ColumnElement[Any]] = []
    for column in columns:
        value = _decoded(column) if isinstance(column.type, JSON) else column
        named += literal_column(f"'{column.key}'"), value
    return _json_objects(*named)


def rows_from(stored: str) -> list[dict[str, Any]]:
    # Not strict, because a NUL from PostgreSQL is not escaped.
    rows: list[dict[str, Any]] = json.loads(stored, strict=False)
    return rows


class next_request_number(_Expression):
    """Of `REQ-0001`. PostgreSQL never gives one twice, so a start that fails leaves a gap."""

    type = Integer()


def _compiler(element: type[_Expression], **templates: str) -> None:
    """The templates get the arguments as {0}, {1} and so on, and all of them as {all}."""

    def compile_as(template: str) -> Callable[..., str]:
        def compiled(element: _Expression, compiler: Any, **options: Any) -> str:
            parts = [compiler.process(part, **options) for part in element.clauses]
            return template.format(*parts, all=", ".join(parts))

        return compiled

    element.inherit_cache = True  # SQLAlchemy looks for it on each class, not on its bases
    for dialect, template in templates.items():
        compiles(element, dialect)(compile_as(template))


_compiler(unindexed, sqlite="({0} || '')", postgresql="{0}")
_compiler(_contains, sqlite="instr({0}, {1}) > 0", postgresql="strpos({0}, {1}) > 0")
_compiler(any_case, sqlite="lower({0})", postgresql="lower(left({0}, 500))")
_compiler(
    as_rows,
    sqlite="json_each({0})",
    postgresql="(SELECT unnest(ARRAY("
    "SELECT json_array_elements_text(CAST({0} AS json)))) AS value)",
)
_compiler(
    _json_objects,
    sqlite="json_group_array(json_object({all}))",
    postgresql="coalesce(CAST(json_agg(json_build_object({all})) AS text), '[]')",
)
_compiler(_decoded, sqlite="json({0})", postgresql="{0}")
_compiler(
    next_request_number,
    sqlite=f"coalesce(({NEWEST_REQUEST}), 0) + 1",
    postgresql=f"nextval('{REQUEST_NUMBERS}')",
)
