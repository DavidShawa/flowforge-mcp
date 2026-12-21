import re
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import (
    JSON,
    URL,
    Column,
    ColumnElement,
    Connection,
    DateTime,
    Dialect,
    ExceptionContext,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Row,
    String,
    Table,
    TypeDecorator,
    UniqueConstraint,
    and_,
    create_engine,
    delete,
    event,
    func,
    insert,
    or_,
    select,
    true,
    update,
)
from sqlalchemy.orm import Session

from flowforge.core.definition import ProcessDefinition, Scalar, ValidatedDefinition
from flowforge.core.directory import Department, Directory, Role, User, UserId
from flowforge.core.engine import (
    Handover,
    InstanceId,
    InstanceState,
    Notified,
    Task,
    TaskId,
    Token,
)
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.seed import DEPARTMENTS, USERS

Tx = Session

BUSY_TIMEOUT_SECONDS = 5.0
REQUEST_ID = re.compile(r"REQ-\d+")
TASK_ID = re.compile(r"(REQ-\d+)-T\d+")

Outcome = Literal["ok", "denied", "failed", "confirmation_required", "declined"]
Involvement = Literal["started_by_me", "waiting_for_me", "acted_on_by_me"]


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

task_handovers = Table(
    "task_handovers",
    metadata,
    Column("task_id", ForeignKey("tasks.id"), primary_key=True),
    Column("position", Integer, primary_key=True),
    Column("from_user", ForeignKey("users.id"), nullable=False),
    Column("to_user", ForeignKey("users.id"), nullable=False),
    Column("comment", String),
)

notifications = Table(
    "notifications",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("instance_id", ForeignKey("instances.id"), nullable=False),
    Column("node_id", String, nullable=False),
    Column("recipient_id", ForeignKey("users.id"), nullable=False),
)

reminders = Table(
    "reminders",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("instance_id", ForeignKey("instances.id"), nullable=False),
    Column("at", UtcDateTime, nullable=False),
)

reminder_recipients = Table(
    "reminder_recipients",
    metadata,
    Column("reminder_id", ForeignKey("reminders.id"), primary_key=True),
    Column("task_id", ForeignKey("tasks.id"), primary_key=True),
    Column("user_id", ForeignKey("users.id"), primary_key=True),
)

idempotency_keys = Table(
    "idempotency_keys",
    metadata,
    Column("user_id", ForeignKey("users.id"), primary_key=True),
    Column("key", String, primary_key=True),
    Column("process_key", ForeignKey("processes.key"), nullable=False),
    # As first submitted. The form of the request changes when it is resubmitted.
    Column("form", JSON, nullable=False),
    Column("instance_id", ForeignKey("instances.id"), nullable=False),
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
class Reminder:
    """One nudge by the applicant, for every task that was pending then."""

    at: datetime
    task_ids: frozenset[TaskId]
    recipients: frozenset[UserId]


@dataclass(frozen=True)
class Decision:
    instance_id: InstanceId
    status: Literal["approved", "rejected"]
    acted_by: UserId
    comment: str | None
    at: datetime


@dataclass(frozen=True)
class UsedKey:
    """What an idempotency key was first used for."""

    process_key: str
    form: Mapping[str, Scalar]
    instance_id: InstanceId


@dataclass(frozen=True)
class AuditEntry:
    at: datetime
    actor_id: UserId
    tool: str
    target_type: Literal["process", "instance", "task"] | None
    target_id: str | None
    outcome: Outcome
    error_code: str | None = None
    detail: dict[str, Any] | None = None


class StoreBusy(Exception):
    """Another process held the lock for longer than the busy timeout. Nothing was changed."""


class Store:
    """Owns the SQLite file. All datetimes in and out are timezone-aware UTC."""

    def __init__(self, path: Path, busy_timeout: float = BUSY_TIMEOUT_SECONDS) -> None:
        self._path = path
        self._busy_timeout = busy_timeout
        self._engine = create_engine(
            URL.create("sqlite", database=str(path)),
            # isolation_level None stops the driver from issuing its own BEGIN.
            connect_args={"timeout": busy_timeout, "isolation_level": None},
        )
        event.listen(self._engine, "connect", _enforce_foreign_keys)
        event.listen(self._engine, "begin", _begin)
        event.listen(self._engine, "handle_error", _raise_when_busy)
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


def _version(row: Row[Any]) -> VersionRecord:
    return VersionRecord(
        id=row.id,
        process_key=row.process_key,
        version_no=row.version_no,
        status=row.status,
        definition=ProcessDefinition.model_validate(row.definition),
    )


def _find_version(tx: Tx, *where: ColumnElement[bool]) -> VersionRecord | None:
    row = tx.execute(select(process_versions).where(*where)).one_or_none()
    return _version(row) if row else None


def process_names(tx: Tx, *, unpublished: bool) -> dict[str, str]:
    """Names by key, in the order of the keys. Processes that only have a draft are optional."""
    query = select(processes.c.key, processes.c.name).order_by(processes.c.key)
    if not unpublished:
        query = query.where(processes.c.current_version_id.is_not(None))
    return {row.key: row.name for row in tx.execute(query)}


def load_process(tx: Tx, key: str) -> ProcessRecord:
    """Raises NOT_FOUND."""
    row = tx.execute(select(processes).where(processes.c.key == key)).one_or_none()
    if row is None:
        raise DomainError(ErrorCode.NOT_FOUND, f"No process with key '{key}'.")
    return ProcessRecord(
        key=row.key,
        name=row.name,
        current=_find_version(tx, process_versions.c.id == row.current_version_id),
        draft=_find_version(tx, process_versions.c.process_key == key, _is_draft),
    )


def versions_of(tx: Tx, key: str) -> list[VersionRecord]:
    """Newest first, the draft included."""
    rows = tx.execute(
        select(process_versions)
        .where(process_versions.c.process_key == key)
        .order_by(process_versions.c.version_no.desc())
    )
    return [_version(row) for row in rows]


def draft_of(process: ProcessRecord) -> VersionRecord:
    """Raises INVALID_STATE without a draft."""
    if process.draft is None:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"Process '{process.key}' has no draft. Call create_draft_from_published first.",
        )
    return process.draft


def _insert_version(tx: Tx, definition: ProcessDefinition, version_no: int) -> VersionRecord:
    row = tx.execute(
        insert(process_versions)
        .values(
            process_key=definition.key,
            version_no=version_no,
            status="draft",
            definition=definition.model_dump(mode="json"),
        )
        .returning(process_versions)
    ).one()
    return _version(row)


def insert_process(tx: Tx, definition: ProcessDefinition) -> VersionRecord:
    """New process with version 1 as a draft. Raises INVALID_STATE when the key exists."""
    key = definition.key
    if tx.scalar(select(processes.c.key).where(processes.c.key == key)):
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"Process '{key}' already exists. Change its draft with update_process_draft. "
            "If it has no draft, call create_draft_from_published first.",
        )
    tx.execute(insert(processes).values(key=key, name=definition.name))
    return _insert_version(tx, definition, 1)


def insert_draft(tx: Tx, definition: ProcessDefinition) -> VersionRecord:
    """Next version as a draft. Raises INVALID_STATE when a draft already exists."""
    key = definition.key
    if load_process(tx, key).draft:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"Process '{key}' already has a draft. Change it with update_process_draft.",
        )
    versions = select(func.max(process_versions.c.version_no)).where(
        process_versions.c.process_key == key
    )
    return _insert_version(tx, definition, tx.scalars(versions).one() + 1)


def replace_draft(tx: Tx, definition: ProcessDefinition) -> VersionRecord:
    """An unpublished process takes the name of its draft.

    Raises NOT_FOUND without a process, INVALID_STATE without a draft.
    """
    draft = draft_of(load_process(tx, definition.key))
    tx.execute(
        update(processes)
        .where(processes.c.key == definition.key, processes.c.current_version_id.is_(None))
        .values(name=definition.name)
    )
    row = tx.execute(
        update(process_versions)
        .where(process_versions.c.id == draft.id)
        .values(definition=definition.model_dump(mode="json"))
        .returning(process_versions)
    ).one()
    return _version(row)


def publish_draft(tx: Tx, key: str) -> VersionRecord:
    """Draft becomes the current version, and the process takes its name.

    Raises NOT_FOUND without a process, INVALID_STATE without a draft.
    """
    draft = draft_of(load_process(tx, key))
    row = tx.execute(
        update(process_versions)
        .where(process_versions.c.id == draft.id)
        .values(status="published")
        .returning(process_versions)
    ).one()
    tx.execute(
        update(processes)
        .where(processes.c.key == key)
        .values(name=draft.definition.name, current_version_id=draft.id)
    )
    return _version(row)


# Length first, because REQ-10000 sorts before REQ-9999 as text.
_newest_first = func.length(instances.c.id).desc(), instances.c.id.desc()


def newest_instances(tx: Tx, limit: int) -> tuple[list[InstanceId], int]:
    """Newest first, and how many there are in total."""
    newest = tx.scalars(select(instances.c.id).order_by(*_newest_first).limit(limit))
    return list(newest), tx.scalars(select(func.count()).select_from(instances)).one()


def next_instance_id(tx: Tx) -> InstanceId:
    """`REQ-0001`, `REQ-0002`, ..."""
    newest, _ = newest_instances(tx, 1)
    number = int(newest[0].removeprefix("REQ-")) + 1 if newest else 1
    return InstanceId(f"REQ-{number:04d}")


def _instance_values(state: InstanceState) -> dict[str, Any]:
    return {
        "applicant_id": state.applicant,
        "status": state.status,
        "form": dict(state.form),
        "round": state.round,
        "next_seq": state.next_seq,
    }


def insert_instance(tx: Tx, version_id: int, state: InstanceState) -> None:
    version = _find_version(tx, process_versions.c.id == version_id)
    if version is None:
        raise DomainError(ErrorCode.NOT_FOUND, f"No process version with id {version_id}.")
    # load_instance() takes being published as proof that the definition is valid.
    if version.status != "published":
        raise DomainError(ErrorCode.INVALID_STATE, "A draft version cannot be run.")
    tx.execute(
        insert(instances).values(id=state.id, version_id=version_id, **_instance_values(state))
    )
    _save_tokens_and_tasks(tx, state)


def save_instance(tx: Tx, state: InstanceState) -> None:
    """Make the stored rows equal to `state`. The instance must exist."""
    updated = tx.scalar(
        update(instances)
        .where(instances.c.id == state.id)
        .values(_instance_values(state))
        .returning(instances.c.id)
    )
    if updated is None:
        raise no_instance(state.id)
    _save_tokens_and_tasks(tx, state)


def no_instance(instance_id: str) -> DomainError:
    """Also for a request that the caller may not see, so it must not depend on what is stored."""
    message = f"No request with id '{instance_id}'. "
    if task := TASK_ID.fullmatch(instance_id):
        message += f"That is the form of a task id. Its request id is {task[1]}."
    else:
        message += (
            "You can see requests that you submitted or have had a task on. search_requests finds "
            "them."
        )
    return DomainError(ErrorCode.NOT_FOUND, message)


def _save_tokens_and_tasks(tx: Tx, state: InstanceState) -> None:
    tx.execute(delete(tokens).where(tokens.c.instance_id == state.id))
    for position, token in enumerate(state.tokens):
        tx.execute(
            insert(tokens).values(asdict(token) | {"instance_id": state.id, "position": position})
        )

    stored = set(tx.scalars(select(tasks.c.id).where(tasks.c.instance_id == state.id)))
    if dropped := stored - {task.id for task in state.tasks}:
        raise ValueError(f"tasks are never deleted, but the state lacks {sorted(dropped)}")
    tx.execute(delete(task_candidates).where(task_candidates.c.task_id.in_(stored)))
    tx.execute(delete(task_handovers).where(task_handovers.c.task_id.in_(stored)))
    for position, task in enumerate(state.tasks):
        values = asdict(task) | {"instance_id": state.id, "position": position}
        del values["candidates"], values["handovers"]
        if task.id in stored:
            tx.execute(update(tasks).where(tasks.c.id == task.id).values(values))
        else:
            tx.execute(insert(tasks).values(values))
        for user_id in task.candidates:
            tx.execute(insert(task_candidates).values(task_id=task.id, user_id=user_id))
        for number, handover in enumerate(task.handovers):
            row = asdict(handover) | {"task_id": task.id, "position": number}
            tx.execute(insert(task_handovers).values(row))


def load_instance(tx: Tx, instance_id: InstanceId) -> InstanceRecord:
    """Raises NOT_FOUND."""
    row = tx.execute(select(instances).where(instances.c.id == instance_id)).one_or_none()
    if row is None:
        raise no_instance(instance_id)
    version = _version(
        tx.execute(select(process_versions).where(process_versions.c.id == row.version_id)).one()
    )
    token_rows = tx.execute(
        select(tokens).where(tokens.c.instance_id == instance_id).order_by(tokens.c.position)
    )
    task_rows = tx.execute(
        select(tasks).where(tasks.c.instance_id == instance_id).order_by(tasks.c.position)
    ).all()
    candidates: dict[TaskId, set[UserId]] = {task.id: set() for task in task_rows}
    for candidate in tx.execute(
        select(task_candidates).where(task_candidates.c.task_id.in_(candidates))
    ):
        candidates[candidate.task_id].add(candidate.user_id)
    handovers: dict[TaskId, list[Handover]] = {task.id: [] for task in task_rows}
    for handover in tx.execute(
        select(task_handovers)
        .where(task_handovers.c.task_id.in_(handovers))
        .order_by(task_handovers.c.position)
    ):
        handovers[handover.task_id].append(
            Handover(handover.from_user, handover.to_user, handover.comment)
        )
    state = InstanceState(
        id=row.id,
        applicant=row.applicant_id,
        form=row.form,
        status=row.status,
        round=row.round,
        next_seq=row.next_seq,
        tokens=tuple(Token(token.id, token.node_id, token.arrived_via) for token in token_rows),
        tasks=tuple(
            Task(
                id=task.id,
                token_id=task.token_id,
                node_id=task.node_id,
                round=task.round,
                candidates=frozenset(candidates[task.id]),
                status=task.status,
                acted_by=task.acted_by,
                comment=task.comment,
                cancelled_by=task.cancelled_by,
                handovers=tuple(handovers[task.id]),
            )
            for task in task_rows
        ),
    )
    return InstanceRecord(version, ValidatedDefinition(version.definition), state)


def instance_of_task(tx: Tx, task_id: TaskId) -> InstanceId:
    """Raises NOT_FOUND."""
    instance_id: InstanceId | None = tx.scalar(
        select(tasks.c.instance_id).where(tasks.c.id == task_id)
    )
    if instance_id is None:
        raise no_task(task_id)
    return instance_id


def no_task(task_id: str) -> DomainError:
    """Also for a task that the caller may not see, so it must not depend on what is stored."""
    message = f"No task with id '{task_id}'. "
    if REQUEST_ID.fullmatch(task_id):
        message += "That is the form of a request id. "
    message += "list_pending_approvals has the task ids."
    return DomainError(ErrorCode.NOT_FOUND, message)


def _has_task(*where: ColumnElement[bool]) -> ColumnElement[bool]:
    """Instances with a task that has a candidate for which this holds."""
    return instances.c.id.in_(select(tasks.c.instance_id).join(task_candidates).where(*where))


def _transferred_by(user_id: UserId) -> ColumnElement[bool]:
    given_away = select(tasks.c.instance_id).join(task_handovers)
    return instances.c.id.in_(given_away.where(task_handovers.c.from_user == user_id))


def _awaits(user_id: UserId) -> ColumnElement[bool]:
    return _has_task(tasks.c.status == "pending", task_candidates.c.user_id == user_id)


def _visible_to(viewer: UserId | None) -> ColumnElement[bool]:
    """The one rule for who may see a request: its applicant and anyone who has or had a task on it.

    The viewer is None for an admin, who sees every request.
    """
    if viewer is None:
        return true()
    return or_(
        instances.c.applicant_id == viewer,
        _has_task(task_candidates.c.user_id == viewer),
        _transferred_by(viewer),
    )


def _involves(user_id: UserId, involvement: Involvement) -> ColumnElement[bool]:
    match involvement:
        case "started_by_me":
            return instances.c.applicant_id == user_id
        case "waiting_for_me":
            return _awaits(user_id)
        case "acted_on_by_me":
            decided = select(tasks.c.instance_id).where(tasks.c.acted_by == user_id)
            return or_(instances.c.id.in_(decided), _transferred_by(user_id))


def is_visible(tx: Tx, instance_id: InstanceId, viewer: UserId | None) -> bool:
    found = select(instances.c.id).where(instances.c.id == instance_id, _visible_to(viewer))
    return tx.scalar(found) is not None


def find_instances(
    tx: Tx,
    user_id: UserId,
    viewer: UserId | None,
    *,
    status: str | None,
    process_key: str | None,
    involvement: Involvement | None,
) -> list[tuple[InstanceId, Mapping[str, Scalar]]]:
    """Ids and forms of the requests that the viewer may see, newest first."""
    query = (
        select(instances.c.id, instances.c.form)
        .join(process_versions)
        .where(_visible_to(viewer))
        .order_by(*_newest_first)
    )
    if status is not None:
        query = query.where(instances.c.status == status)
    if process_key is not None:
        query = query.where(process_versions.c.process_key == process_key)
    if involvement is not None:
        query = query.where(_involves(user_id, involvement))
    return [(row.id, row.form) for row in tx.execute(query)]


def instances_awaiting(tx: Tx, user_id: UserId) -> list[InstanceId]:
    """Instances with a pending task that lists the user as a candidate, oldest first."""
    return list(
        tx.scalars(
            select(instances.c.id)
            .where(_awaits(user_id))
            .order_by(func.length(instances.c.id), instances.c.id)
        )
    )


def insert_notifications(tx: Tx, instance_id: InstanceId, events: Iterable[Notified]) -> None:
    for notified in events:
        for recipient in sorted(notified.recipients):
            tx.execute(
                insert(notifications).values(
                    instance_id=instance_id, node_id=notified.node_id, recipient_id=recipient
                )
            )


def load_notifications(tx: Tx, instance_id: InstanceId) -> list[Notified]:
    recipients: defaultdict[str, set[UserId]] = defaultdict(set)
    sent = select(notifications).where(notifications.c.instance_id == instance_id)
    for row in tx.execute(sent.order_by(notifications.c.id)):
        recipients[row.node_id].add(UserId(row.recipient_id))
    return [Notified(node_id, frozenset(people)) for node_id, people in recipients.items()]


def insert_reminder(
    tx: Tx, instance_id: InstanceId, at: datetime, pending: Iterable[Task]
) -> Reminder:
    """One reminder for everyone who holds one of these tasks."""
    reminder_id = tx.scalar(
        insert(reminders).values(instance_id=instance_id, at=at).returning(reminders.c.id)
    )
    held = [(task.id, user_id) for task in pending for user_id in sorted(task.candidates)]
    for task_id, user_id in held:
        tx.execute(
            insert(reminder_recipients).values(
                reminder_id=reminder_id, task_id=task_id, user_id=user_id
            )
        )
    return Reminder(at, frozenset(t for t, _ in held), frozenset(u for _, u in held))


def load_reminders(tx: Tx, instance_id: InstanceId) -> list[Reminder]:
    """Oldest first."""
    sent: dict[int, datetime] = {}
    held: defaultdict[int, list[tuple[TaskId, UserId]]] = defaultdict(list)
    for row in tx.execute(
        select(reminders.c.id, reminders.c.at, reminder_recipients)
        .join(reminder_recipients)
        .where(reminders.c.instance_id == instance_id)
        .order_by(reminders.c.id)
    ):
        sent[row.id] = row.at
        held[row.id].append((row.task_id, row.user_id))
    return [
        Reminder(at, frozenset(t for t, _ in held[id_]), frozenset(u for _, u in held[id_]))
        for id_, at in sent.items()
    ]


def find_key(tx: Tx, user_id: UserId, key: str) -> UsedKey | None:
    row = tx.execute(
        select(idempotency_keys).where(
            idempotency_keys.c.user_id == user_id, idempotency_keys.c.key == key
        )
    ).one_or_none()
    return UsedKey(row.process_key, row.form, row.instance_id) if row else None


def insert_key(tx: Tx, user_id: UserId, key: str, used: UsedKey) -> None:
    tx.execute(insert(idempotency_keys).values(asdict(used) | {"user_id": user_id, "key": key}))


def insert_confirmation(tx: Tx, token: ConfirmationToken) -> None:
    tx.execute(insert(confirmation_tokens).values(asdict(token)))


def find_confirmation(tx: Tx, token_hash: str) -> ConfirmationToken | None:
    row = tx.execute(
        select(confirmation_tokens).where(confirmation_tokens.c.token_hash == token_hash)
    ).one_or_none()
    return ConfirmationToken(**row._asdict()) if row else None


def mark_confirmation_used(tx: Tx, token_hash: str, at: datetime) -> None:
    """Raises CONFIRMATION_INVALID when the token is unknown, expired or already used.

    Read `at` inside this transaction, because a token can expire while it waits for the lock.
    """
    marked = tx.scalar(
        update(confirmation_tokens)
        .where(
            confirmation_tokens.c.token_hash == token_hash,
            confirmation_tokens.c.used_at.is_(None),
            confirmation_tokens.c.expires_at > at,
        )
        .values(used_at=at)
        .returning(confirmation_tokens.c.token_hash)
    )
    if marked is None:
        raise DomainError(
            ErrorCode.CONFIRMATION_INVALID,
            "The confirmation token is unknown, expired or already used. Nothing was changed. "
            "Call this tool again without confirmation_token to get a new summary.",
        )


def insert_audit(tx: Tx, entry: AuditEntry) -> None:
    tx.execute(insert(audit_log).values(asdict(entry)))


_audit_columns = [audit_log.c[field.name] for field in fields(AuditEntry)]


def list_audit(tx: Tx, *where: ColumnElement[bool]) -> list[AuditEntry]:
    """Oldest first."""
    rows = tx.execute(select(*_audit_columns).where(*where).order_by(audit_log.c.id))
    return [AuditEntry(**row._asdict()) for row in rows]


def successes_on_instances(tx: Tx, ids: Sequence[InstanceId]) -> list[AuditEntry]:
    """Oldest first."""
    return list_audit(
        tx,
        audit_log.c.target_type == "instance",
        audit_log.c.target_id.in_(ids),
        audit_log.c.outcome == "ok",
    )


def search_audit(
    tx: Tx,
    limit: int,
    *,
    instance_id: InstanceId | None,
    actor: str | None,
    tool: str | None,
    outcome: str | None,
) -> tuple[list[AuditEntry], int]:
    """Newest first, and how many rows match in total."""
    where: list[ColumnElement[bool]] = []
    if instance_id is not None:
        target, kind = audit_log.c.target_id, audit_log.c.target_type
        # A refused call on a task has the task as its target.
        on_a_task = target.startswith(f"{instance_id}-T", autoescape=True)
        where.append(
            or_(and_(kind == "instance", target == instance_id), and_(kind == "task", on_a_task))
        )
    wanted = {"actor_id": actor, "tool": tool, "outcome": outcome}
    where += [audit_log.c[name] == value for name, value in wanted.items() if value is not None]
    rows = tx.execute(
        select(*_audit_columns).where(*where).order_by(audit_log.c.id.desc()).limit(limit)
    )
    total = tx.scalars(select(func.count()).select_from(audit_log).where(*where)).one()
    return [AuditEntry(**row._asdict()) for row in rows], total


def recent_decisions(
    tx: Tx,
    viewer: UserId | None,
    process_key: str,
    node_id: str,
    *,
    besides: InstanceId,
    limit: int,
) -> list[Decision]:
    """Newest first, from the other requests that the viewer may see, whatever their version.

    Only the audit log knows when a task was decided.
    """
    rows = tx.execute(
        select(
            tasks.c.instance_id, tasks.c.status, tasks.c.acted_by, tasks.c.comment, audit_log.c.at
        )
        .join_from(tasks, audit_log, audit_log.c.detail["task_id"].as_string() == tasks.c.id)
        .join(instances, instances.c.id == tasks.c.instance_id)
        .join(process_versions)
        .where(
            audit_log.c.tool.in_(("approve_request", "reject_request")),
            audit_log.c.outcome == "ok",
            process_versions.c.process_key == process_key,
            tasks.c.node_id == node_id,
            instances.c.id != besides,
            _visible_to(viewer),
        )
        .order_by(audit_log.c.id.desc())
        .limit(limit)
    )
    return [Decision(**row._asdict()) for row in rows]


def newest_audit(tx: Tx, limit: int) -> list[tuple[int, AuditEntry]]:
    """Ids and entries, newest first."""
    rows = tx.execute(
        select(audit_log.c.id, *_audit_columns).order_by(audit_log.c.id.desc()).limit(limit)
    )
    return [(row.id, AuditEntry(*row[1:])) for row in rows]
