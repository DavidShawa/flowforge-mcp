"""The tables. Every datetime goes in and comes out as timezone-aware UTC."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    ColumnElement,
    DateTime,
    Dialect,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Sequence,
    Table,
    TypeDecorator,
    UniqueConstraint,
    func,
    literal_column,
)

from flowforge.store.backends import REQUEST_NUMBERS, SURVIVES_RESET, RowNumber, Text, any_case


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


def only_where(condition: ColumnElement[bool]) -> dict[str, Any]:
    """For an index of only these rows."""
    return {"sqlite_where": condition, "postgresql_where": condition}


metadata = MetaData()
Sequence(REQUEST_NUMBERS, data_type=BigInteger, metadata=metadata)  # SQLite makes none

departments = Table(
    "departments",
    metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("manager_id", _deferred_fk("users.id", "fk_department_manager"), nullable=False),
)

users = Table(
    "users",
    metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("department_id", ForeignKey("departments.id"), nullable=False),
    Column("roles", JSON, nullable=False),
)

processes = Table(
    "processes",
    metadata,
    Column("key", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("current_version_id", _deferred_fk("process_versions.id", "fk_process_current_version")),
)

process_versions = Table(
    "process_versions",
    metadata,
    Column("id", RowNumber, primary_key=True),
    Column("process_key", ForeignKey("processes.key"), nullable=False),
    Column("version_no", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("definition", JSON, nullable=False),
    UniqueConstraint("process_key", "version_no"),
)

is_draft = process_versions.c.status == "draft"

Index(
    "one_draft_per_process",
    process_versions.c.process_key,
    unique=True,
    **only_where(is_draft),
)

instances = Table(
    "instances",
    metadata,
    Column("id", Text, primary_key=True),
    Column("version_id", ForeignKey("process_versions.id"), nullable=False),
    Column("applicant_id", ForeignKey("users.id"), nullable=False),
    Column("status", Text, nullable=False),
    Column("form", JSON, nullable=False),
    Column("round", Integer, nullable=False),
    Column("next_seq", Integer, nullable=False),
)

# Written by store/texts.py, together with the request.
instance_texts = Table(
    "instance_texts",
    metadata,
    Column("instance_id", ForeignKey("instances.id"), primary_key=True),
    Column("folded", Text, nullable=False),
)

# Only of requests that have begun again at the start event. A request without a row never has.
instance_routes = Table(
    "instance_routes",
    metadata,
    Column("instance_id", ForeignKey("instances.id"), primary_key=True),
    Column("path_from_round", Integer, nullable=False),
)

tokens = Table(
    "tokens",
    metadata,
    Column("instance_id", ForeignKey("instances.id"), primary_key=True),
    Column("id", Text, primary_key=True),
    Column("position", Integer, nullable=False),
    Column("node_id", Text, nullable=False),
    Column("arrived_via", Text),
)

tasks = Table(
    "tasks",
    metadata,
    Column("id", Text, primary_key=True),
    Column("instance_id", ForeignKey("instances.id"), nullable=False),
    Column("position", Integer, nullable=False),
    # Not a foreign key: a task outlives its token.
    Column("token_id", Text, nullable=False),
    Column("node_id", Text, nullable=False),
    Column("round", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("acted_by", ForeignKey("users.id")),
    Column("comment", Text),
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
    Column("comment", Text),
)

notifications = Table(
    "notifications",
    metadata,
    Column("id", RowNumber, primary_key=True),
    Column("instance_id", ForeignKey("instances.id"), nullable=False),
    Column("node_id", Text, nullable=False),
    Column("recipient_id", ForeignKey("users.id"), nullable=False),
)


def _now() -> datetime:
    return datetime.now(UTC)


# What an outside system has to hear, one row for each time that a step notifies. It is waiting
# while `next_try_at` is set, which is also until when a worker has claimed it. It is delivered once
# `delivered_at` is set, and has failed for good when neither is.
outbox = Table(
    "outbox",
    metadata,
    Column("id", Text, primary_key=True),
    Column("instance_id", ForeignKey("instances.id"), nullable=False),
    Column("node_id", Text, nullable=False),
    Column("recipient_ids", JSON, nullable=False),
    Column("created_at", UtcDateTime, nullable=False, default=_now),
    Column("failures", Integer, nullable=False, default=0),
    Column("next_try_at", UtcDateTime, default=_now),
    Column("delivered_at", UtcDateTime),
    Column("last_error", Text),
)

# One row from the moment on at which a worker first had an outside system to tell. Until then, no
# notification leaves anything in the outbox. A reset keeps it, because the worker may still run.
outbox_use = Table(
    "outbox_use",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("since", UtcDateTime, nullable=False, default=_now),
    info={SURVIVES_RESET: True},
)

reminders = Table(
    "reminders",
    metadata,
    Column("id", RowNumber, primary_key=True),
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
    Column("key", Text, primary_key=True),
    Column("process_key", ForeignKey("processes.key"), nullable=False),
    # As first submitted. The form of the request changes when it is resubmitted.
    Column("form", JSON, nullable=False),
    Column("instance_id", ForeignKey("instances.id"), nullable=False),
)

confirmation_tokens = Table(
    "confirmation_tokens",
    metadata,
    Column("token_hash", Text, primary_key=True),
    Column("user_id", ForeignKey("users.id"), nullable=False),
    Column("fingerprint", Text, nullable=False),
    Column("expires_at", UtcDateTime, nullable=False),
    Column("used_at", UtcDateTime),
)

audit_log = Table(
    "audit_log",
    metadata,
    Column("id", RowNumber, primary_key=True),
    Column("at", UtcDateTime, nullable=False),
    Column("actor_id", ForeignKey("users.id"), nullable=False),
    Column("tool", Text, nullable=False),
    Column("target_type", Text),
    Column("target_id", Text),
    Column("outcome", Text, nullable=False),
    Column("error_code", Text),
    Column("detail", JSON(none_as_null=True)),
)

# How the call of an audit row went. A row that older code wrote has none.
audit_log_stats = Table(
    "audit_log_stats",
    metadata,
    Column("audit_id", ForeignKey("audit_log.id"), primary_key=True),
    Column("stages", JSON, nullable=False),
    Column("protocol_version", Text),
    Column("transport", Text, nullable=False),
    Column("client_name", Text),
    Column("result_bytes", Integer, nullable=False),
)

# --- Sign-in over HTTP. The accounts are the rows of `users`. ---

passwords = Table(
    "passwords",
    metadata,
    Column("user_id", ForeignKey("users.id"), primary_key=True),
    Column("scrypt", Text, nullable=False),
    Column("set_at", UtcDateTime, nullable=False),
)

oauth_clients = Table(
    "oauth_clients",
    metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text),
    Column("redirect_uris", JSON, nullable=False),
    Column("registered_at", UtcDateTime, nullable=False),
)

sign_ins = Table(
    "sign_ins",
    metadata,
    # Random, so that a code from before a reset can never point to a later sign-in.
    Column("id", Text, primary_key=True),
    Column("user_id", ForeignKey("users.id"), nullable=False),
    Column("client_id", ForeignKey("oauth_clients.id"), nullable=False),
    Column("resource", Text, nullable=False),
    Column("started_at", UtcDateTime, nullable=False),
    Column("ended_at", UtcDateTime),
)

sign_in_tokens = Table(
    "sign_in_tokens",
    metadata,
    Column("token_hash", Text, primary_key=True),
    Column("sign_in_id", ForeignKey("sign_ins.id"), nullable=False),
    Column("kind", Text, nullable=False),
    Column("expires_at", UtcDateTime, nullable=False),
    Column("used_at", UtcDateTime),
)

sign_in_events = Table(
    "sign_in_events",
    metadata,
    Column("id", RowNumber, primary_key=True),
    Column("at", UtcDateTime, nullable=False),
    # Empty when nobody has the name that was typed. It could be a password, so it is not kept.
    Column("user_id", ForeignKey("users.id")),
    # A copy, because a client that never led to a sign-in is deleted.
    Column("client_name", Text),
    Column("event", Text, nullable=False),
)

# --- Indexes ---
# SQLite has no statistics about these tables, so it takes any index on a column that a query
# compares, even when nearly every row matches. That is slower than reading the table. So there is
# none for the requests that are completed or for the calls that succeeded.


# Literals, because SQLite uses a partial index only when the query repeats its condition as text.
on_a_task = audit_log.c.target_type == literal_column("'task'")
is_open = instances.c.status != literal_column("'completed'")
is_not_ok = audit_log.c.outcome != literal_column("'ok'")
is_pending = tasks.c.status == literal_column("'pending'")
is_undelivered = outbox.c.delivered_at.is_(None)

Index("instances_by_age", func.length(instances.c.id), instances.c.id)
Index("instances_by_applicant", instances.c.applicant_id)
Index("instances_open", instances.c.status, **only_where(is_open))
Index("tasks_by_instance", tasks.c.instance_id)
Index("tasks_by_actor", tasks.c.acted_by)
Index("tasks_pending", tasks.c.status, tasks.c.id, **only_where(is_pending))
Index("task_candidates_by_user", task_candidates.c.user_id, task_candidates.c.task_id)
Index("task_handovers_by_giver", task_handovers.c.from_user)
Index("notifications_by_instance", notifications.c.instance_id)
Index("outbox_undelivered", outbox.c.next_try_at, **only_where(is_undelivered))
Index("reminders_by_instance", reminders.c.instance_id)
# A caller can type a target of any length, and only this kind of index takes it on PostgreSQL.
Index("audit_log_by_target", audit_log.c.target_id, postgresql_using="hash")
Index("audit_log_by_task", any_case(audit_log.c.target_id), **only_where(on_a_task))
Index("audit_log_by_actor", audit_log.c.actor_id)
Index("audit_log_not_ok", audit_log.c.outcome, **only_where(is_not_ok))
