import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import (
    JSON,
    URL,
    Column,
    Connection,
    DateTime,
    Dialect,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    TypeDecorator,
    UniqueConstraint,
    create_engine,
    event,
    insert,
    select,
)
from sqlalchemy.orm import Session

from flowforge.core.definition import ProcessDefinition, ValidatedDefinition
from flowforge.core.directory import Department, Directory, Role, User, UserId
from flowforge.core.engine import InstanceId, InstanceState, Notified, TaskId
from flowforge.seed import DEPARTMENTS, USERS

Tx = Session

BUSY_TIMEOUT_SECONDS = 5.0


class UtcDateTime(TypeDecorator[datetime]):
    """SQLite drops the offset, so everything is converted to UTC on the way in."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.utcoffset() is None:
            raise ValueError(f"naive datetime: {value!r}")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _deferred_fk(target: str, name: str) -> ForeignKey:
    """For references that form a cycle: checked at commit, and ignored when ordering tables."""
    return ForeignKey(target, name=name, use_alter=True, deferrable=True, initially="DEFERRED")


metadata = MetaData()

departments = Table(
    "departments",
    metadata,
    Column("id", String, primary_key=True),
    Column("name", String, nullable=False),
    Column("manager_id", _deferred_fk("users.id", "fk_department_manager"), nullable=False),
)

users = Table(
    "users",
    metadata,
    Column("id", String, primary_key=True),
    Column("name", String, nullable=False),
    Column("department_id", ForeignKey("departments.id"), nullable=False),
    Column("roles", JSON, nullable=False),
)

processes = Table(
    "processes",
    metadata,
    Column("key", String, primary_key=True),
    Column("name", String, nullable=False),
    Column("current_version_id", _deferred_fk("process_versions.id", "fk_process_current_version")),
)

process_versions = Table(
    "process_versions",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("process_key", ForeignKey("processes.key"), nullable=False),
    Column("version_no", Integer, nullable=False),
    Column("status", String, nullable=False),
    Column("definition", JSON, nullable=False),
    UniqueConstraint("process_key", "version_no"),
)
_is_draft = process_versions.c.status == "draft"
Index(
    "one_draft_per_process",
    process_versions.c.process_key,
    unique=True,
    sqlite_where=_is_draft,
    postgresql_where=_is_draft,
)

instances = Table(
    "instances",
    metadata,
    Column("id", String, primary_key=True),
    Column("version_id", ForeignKey("process_versions.id"), nullable=False),
    Column("applicant_id", ForeignKey("users.id"), nullable=False),
    Column("status", String, nullable=False),
    Column("form", JSON, nullable=False),
    Column("round", Integer, nullable=False),
    Column("next_seq", Integer, nullable=False),
)

tokens = Table(
    "tokens",
    metadata,
    Column("instance_id", ForeignKey("instances.id"), primary_key=True),
    Column("id", String, primary_key=True),
    Column("position", Integer, nullable=False),
    Column("node_id", String, nullable=False),
    Column("arrived_via", String),
)

tasks = Table(
    "tasks",
    metadata,
    Column("id", String, primary_key=True),
    Column("instance_id", ForeignKey("instances.id"), nullable=False),
    Column("position", Integer, nullable=False),
    # Not a foreign key: a task outlives its token.
    Column("token_id", String, nullable=False),
    Column("node_id", String, nullable=False),
    Column("round", Integer, nullable=False),
    Column("status", String, nullable=False),
    Column("acted_by", ForeignKey("users.id")),
    Column("comment", String),
    Column("cancelled_by", _deferred_fk("tasks.id", "fk_task_cancelled_by")),
)

task_candidates = Table(
    "task_candidates",
    metadata,
    Column("task_id", ForeignKey("tasks.id"), primary_key=True),
    Column("user_id", ForeignKey("users.id"), primary_key=True),
)

notifications = Table(
    "notifications",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("instance_id", ForeignKey("instances.id"), nullable=False),
    Column("node_id", String, nullable=False),
    Column("recipient_id", ForeignKey("users.id"), nullable=False),
)

confirmation_tokens = Table(
    "confirmation_tokens",
    metadata,
    Column("token_hash", String, primary_key=True),
    Column("user_id", ForeignKey("users.id"), nullable=False),
    Column("fingerprint", String, nullable=False),
    Column("expires_at", UtcDateTime, nullable=False),
    Column("used_at", UtcDateTime),
)

audit_log = Table(
    "audit_log",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("at", UtcDateTime, nullable=False),
    Column("actor_id", ForeignKey("users.id"), nullable=False),
    Column("tool", String, nullable=False),
    Column("target_type", String),
    Column("target_id", String),
    Column("outcome", String, nullable=False),
    Column("error_code", String),
    Column("detail", JSON(none_as_null=True)),
)


@dataclass(frozen=True)
class VersionRecord:
    id: int
    process_key: str
    version_no: int
    status: Literal["draft", "published"]
    definition: ProcessDefinition


@dataclass(frozen=True)
class ProcessRecord:
    key: str
    name: str
    current: VersionRecord | None
    draft: VersionRecord | None


@dataclass(frozen=True)
class InstanceRecord:
    version: VersionRecord
    defn: ValidatedDefinition
    state: InstanceState


@dataclass(frozen=True)
class ConfirmationToken:
    token_hash: str
    user_id: UserId
    fingerprint: str
    expires_at: datetime
    used_at: datetime | None = None


@dataclass(frozen=True)
class AuditEntry:
    at: datetime
    actor_id: UserId
    tool: str
    target_type: Literal["process", "instance", "task"] | None
    target_id: str | None
    outcome: Literal["ok", "denied", "failed", "confirmation_required", "declined"]
    error_code: str | None = None
    detail: dict[str, Any] | None = None


class Store:
    """Owns the SQLite file. All datetimes in and out are timezone-aware UTC."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._engine = create_engine(
            URL.create("sqlite", database=str(path)),
            # isolation_level None stops the driver from issuing its own BEGIN.
            connect_args={"timeout": BUSY_TIMEOUT_SECONDS, "isolation_level": None},
        )
        event.listen(self._engine, "connect", _enforce_foreign_keys)
        event.listen(self._engine, "begin", _begin)
        self._writer = self._engine.execution_options(begin="BEGIN IMMEDIATE")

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
        with Session(self._writer) as tx, tx.begin():
            tx.connection()  # a session begins lazily, and the lock is needed from the start
            yield tx

    @contextmanager
    def preview(self) -> Iterator[Tx]:
        """BEGIN IMMEDIATE. Always rolls back."""
        with Session(self._writer) as tx:
            tx.connection()
            yield tx

    @contextmanager
    def read(self) -> Iterator[Tx]:
        with Session(self._engine) as tx:
            yield tx

    def _prepare_file(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + BUSY_TIMEOUT_SECONDS
        with closing(self._engine.raw_connection()) as conn:
            while True:
                try:
                    conn.cursor().execute("PRAGMA journal_mode=WAL").fetchall()
                    return
                except sqlite3.OperationalError as error:
                    # SQLite can skip the busy timeout when two connections switch to WAL at once.
                    busy = error.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
                    if not busy or time.monotonic() > deadline:
                        raise
                    time.sleep(0.01)


def _enforce_foreign_keys(connection: sqlite3.Connection, _record: object) -> None:
    connection.execute("PRAGMA foreign_keys=ON")


def _begin(conn: Connection) -> None:
    conn.exec_driver_sql(conn.get_execution_options().get("begin", "BEGIN"))


def _create(conn: Connection) -> None:
    metadata.create_all(conn)
    existing = set(conn.scalars(select(departments.c.id)))
    for department in DEPARTMENTS:
        if department.id not in existing:
            conn.execute(insert(departments).values(asdict(department)))
    existing = set(conn.scalars(select(users.c.id)))
    for user in USERS:
        if user.id not in existing:
            conn.execute(insert(users).values(asdict(user) | {"roles": sorted(user.roles)}))


def load_directory(tx: Tx) -> Directory:
    return Directory(
        users={
            row.id: User(row.id, row.name, row.department_id, frozenset(map(Role, row.roles)))
            for row in tx.execute(select(users))
        },
        departments={
            row.id: Department(row.id, row.name, row.manager_id)
            for row in tx.execute(select(departments))
        },
    )


def load_process(tx: Tx, key: str) -> ProcessRecord:
    """Raises NOT_FOUND."""
    raise NotImplementedError


def insert_process(tx: Tx, definition: ProcessDefinition) -> VersionRecord:
    """New process with version 1 as a draft. Raises INVALID_STATE when the key exists."""
    raise NotImplementedError


def insert_draft(tx: Tx, definition: ProcessDefinition) -> VersionRecord:
    """Next version as a draft. Raises INVALID_STATE when a draft already exists."""
    raise NotImplementedError


def replace_draft(tx: Tx, definition: ProcessDefinition) -> VersionRecord:
    """Raises NOT_FOUND without a process, INVALID_STATE without a draft."""
    raise NotImplementedError


def publish_draft(tx: Tx, key: str) -> VersionRecord:
    """Draft becomes the current version, and the process takes its name.

    Raises NOT_FOUND without a process, INVALID_STATE without a draft.
    """
    raise NotImplementedError


def next_instance_id(tx: Tx) -> InstanceId:
    """`REQ-0001`, `REQ-0002`, ..."""
    raise NotImplementedError


def insert_instance(tx: Tx, version_id: int, state: InstanceState) -> None:
    raise NotImplementedError


def save_instance(tx: Tx, state: InstanceState) -> None:
    """Make the stored rows equal to `state`. The instance must exist."""
    raise NotImplementedError


def load_instance(tx: Tx, instance_id: InstanceId) -> InstanceRecord:
    """Raises NOT_FOUND."""
    raise NotImplementedError


def instance_of_task(tx: Tx, task_id: TaskId) -> InstanceId:
    """Raises NOT_FOUND."""
    raise NotImplementedError


def instances_awaiting(tx: Tx, user_id: UserId) -> list[InstanceId]:
    """Instances with a pending task that lists the user as a candidate, oldest first."""
    raise NotImplementedError


def insert_notifications(tx: Tx, instance_id: InstanceId, events: Iterable[Notified]) -> None:
    raise NotImplementedError


def insert_confirmation(tx: Tx, token: ConfirmationToken) -> None:
    raise NotImplementedError


def find_confirmation(tx: Tx, token_hash: str) -> ConfirmationToken | None:
    raise NotImplementedError


def mark_confirmation_used(tx: Tx, token_hash: str, at: datetime) -> None:
    raise NotImplementedError


def insert_audit(tx: Tx, entry: AuditEntry) -> None:
    tx.execute(insert(audit_log).values(asdict(entry)))


def list_audit(tx: Tx) -> list[AuditEntry]:
    """Oldest first."""
    columns = [audit_log.c[field.name] for field in fields(AuditEntry)]
    rows = tx.execute(select(*columns).order_by(audit_log.c.id))
    return [AuditEntry(**row._asdict()) for row in rows]
