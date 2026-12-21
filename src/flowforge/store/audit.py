"""The audit log: one row for each tool call."""

from collections.abc import Sequence
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import ColumnElement, and_, func, insert, or_, select

from flowforge.core.directory import UserId
from flowforge.core.state import InstanceId
from flowforge.store.database import Tx
from flowforge.store.schema import audit_log

Outcome = Literal["ok", "denied", "failed", "confirmation_required", "declined"]
TargetType = Literal["process", "instance", "task"]


@dataclass(frozen=True)
class AuditEntry:
    at: datetime
    actor_id: UserId
    tool: str
    target_type: TargetType | None
    target_id: str | None
    outcome: Outcome
    error_code: str | None = None
    detail: dict[str, Any] | None = None  # as stored. audit_detail.read_detail() reads it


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


def newest_audit(tx: Tx, limit: int) -> list[tuple[int, AuditEntry]]:
    """Ids and entries, newest first."""
    rows = tx.execute(
        select(audit_log.c.id, *_audit_columns).order_by(audit_log.c.id.desc()).limit(limit)
    )
    return [(row.id, AuditEntry(*row[1:])) for row in rows]
