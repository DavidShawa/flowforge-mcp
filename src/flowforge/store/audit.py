"""The audit log: one row for each tool call and each resource read."""

import re
from collections.abc import Collection, Sequence
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from operator import itemgetter
from typing import Any, Literal

from sqlalchemy import ColumnElement, TextClause, and_, func, insert, or_, select, true

from flowforge.core.directory import UserId
from flowforge.core.state import InstanceId
from flowforge.store.backends import (
    any_case,
    committed_after,
    committed_now,
    in_order_of_writing,
    leaves_gaps,
    unindexed,
    was_committed_lately,
)
from flowforge.store.database import Tx
from flowforge.store.schema import audit_log, audit_log_stats, is_not_ok, on_a_task

Outcome = Literal["ok", "denied", "failed", "confirmation_required", "declined"]
TargetType = Literal["process", "instance", "task"]
Transport = Literal["stdio", "http"]
READ_AT_ONCE = 200  # rows of the log, by whoever may stop early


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


@dataclass(frozen=True)
class CallStats:
    """How a call went, without anything that was said in it."""

    stages: list[dict[str, Any]]  # as stored. stages.Stages makes it
    protocol_version: str | None
    transport: Transport
    client_name: str | None  # what the client calls itself
    result_bytes: int


@dataclass(frozen=True)
class LogPlace:
    """A row of the log. The time tells it from one that got the same id after a reset."""

    id: int
    at: datetime


@dataclass(frozen=True)
class ReadUpTo:
    """How far someone who follows the log has read it: all that one state of the database had."""

    newest: LogPlace  # the row with the highest id. When it is gone, the database was reset
    state: str  # as from `committed_now`

    @property
    def name(self) -> str:
        """For `named_place`."""
        return f"{self.newest.id}-{self.state}" if self.state else str(self.newest.id)


@dataclass(frozen=True)
class CallTiming:
    """What the numbers about the load are made from."""

    id: int
    at: datetime
    tool: str
    error_code: str | None
    stages: list[dict[str, Any]] | None  # None when older code wrote the row


def insert_audit(tx: Tx, entry: AuditEntry) -> int:
    """Returns the id of the row."""
    id_: int = tx.scalars(insert(audit_log).values(asdict(entry)).returning(audit_log.c.id)).one()
    return id_


def insert_call_stats(tx: Tx, audit_id: int, stats: CallStats) -> None:
    tx.execute(insert(audit_log_stats).values(audit_id=audit_id, **vars(stats)))


_audit_columns = [audit_log.c[field.name] for field in fields(AuditEntry)]
_stats_columns = [audit_log_stats.c[field.name] for field in fields(CallStats)]


def list_audit(tx: Tx, *where: ColumnElement[bool] | TextClause) -> list[AuditEntry]:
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


def newest_successes(
    tx: Tx, instance_id: InstanceId, tools: Collection[str], limit: int
) -> list[AuditEntry]:
    """The newest calls of these tools on one request, oldest first. A repeated start did nothing,
    so it is left out here, before the limit counts."""
    rows = tx.execute(
        select(*_audit_columns)
        .where(
            audit_log.c.target_type == "instance",
            audit_log.c.target_id == instance_id,
            audit_log.c.outcome == "ok",
            audit_log.c.tool.in_(tools),
            audit_log.c.detail["is_replay"].as_boolean().is_not(True),
        )
        .order_by(audit_log.c.id.desc())
        .limit(limit)
    )
    return [AuditEntry(**row._asdict()) for row in rows][::-1]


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
    found_by_index = instance_id is not None
    if instance_id is not None:
        target = audit_log.c.target_id
        # A refused call on a task has the task as its target, as the caller typed it. So the case
        # does not matter. U is the letter after T.
        of_its_tasks = and_(
            on_a_task,
            any_case(target) >= func.lower(f"{instance_id}-T"),
            any_case(target) < func.lower(f"{instance_id}-U"),
        )
        of_itself = and_(audit_log.c.target_type == "instance", target == instance_id)
        where.append(or_(of_itself, of_its_tasks))
    if tool is not None:
        where.append(audit_log.c.tool == tool)
    if outcome is not None:
        where.append(audit_log.c.outcome == outcome)
        if outcome != "ok" and not found_by_index:
            where.append(is_not_ok)
            found_by_index = True
    if actor is not None:
        by = audit_log.c.actor_id
        where.append((unindexed(by) if found_by_index else by) == actor)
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


def newest_audit_except(
    tx: Tx, tools: Collection[str], limit: int, reach: int
) -> list[tuple[int, AuditEntry]]:
    """As newest_audit, without the calls of these tools. It looks at the newest `reach` rows only,
    or a log with nothing else in it would be read to its start."""
    start = select(func.max(audit_log.c.id) - reach).scalar_subquery()
    rows = tx.execute(
        select(audit_log.c.id, *_audit_columns)
        .where(audit_log.c.id > start, audit_log.c.tool.not_in(tools))
        .order_by(audit_log.c.id.desc())
        .limit(limit)
    )
    return [(row.id, AuditEntry(*row[1:])) for row in rows]


def newest_calls(tx: Tx, limit: int) -> list[tuple[int, AuditEntry, CallStats | None]]:
    """Ids, entries and how each call went, newest first. Older code wrote rows without stats."""
    stats = audit_log_stats.c
    rows = tx.execute(
        select(audit_log.c.id, *_audit_columns, *_stats_columns)
        .join_from(audit_log, audit_log_stats, stats.audit_id == audit_log.c.id, isouter=True)
        .order_by(audit_log.c.id.desc())
        .limit(limit)
    )
    end = 1 + len(_audit_columns)
    return [
        (row.id, AuditEntry(*row[1:end]), None if row.transport is None else CallStats(*row[end:]))
        for row in rows
    ]


_timings = select(
    audit_log.c.id,
    audit_log.c.at,
    audit_log.c.tool,
    audit_log.c.error_code,
    audit_log_stats.c.stages,
).join_from(audit_log, audit_log_stats, audit_log_stats.c.audit_id == audit_log.c.id, isouter=True)


def newest_timings(
    tx: Tx, after: LogPlace | None, since: datetime, limit: int
) -> tuple[list[CallTiming], int]:
    """The calls after that row, newest first. None means the start of the log. With the id after
    which this has read everything that is committed.

    It reads from the end of the log and stops at the first call from before `since`, because the
    log has no index on the time.
    """
    read_after = after.id if after else 0
    rows = tx.execute(
        _timings.where(audit_log.c.id > read_after)
        .order_by(audit_log.c.id.desc())
        .limit(limit)
        .execution_options(yield_per=READ_AT_ONCE)  # or PostgreSQL would send all of them at once
    )
    calls: list[CallTiming] = []
    for row in rows:
        call = CallTiming(*row)
        if call.at < since:
            read_after = call.id
            break
        calls.append(call)
    rows.close()
    return calls, calls[-1].id - 1 if len(calls) == limit else read_after


def timings_of(tx: Tx, ids: Collection[int]) -> list[CallTiming]:
    """Those of these calls that are in the log, in no order."""
    return [CallTiming(*row) for row in tx.execute(_timings.where(audit_log.c.id.in_(ids)))]


def newest_audit_id(tx: Tx) -> int:
    """0 when the log is empty."""
    return tx.scalar(select(func.max(audit_log.c.id))) or 0


def audit_size(tx: Tx) -> tuple[int, bool]:
    """How many rows there are, and whether that is exact.

    It is the highest id, because no row is ever deleted and counting would read the whole log.
    Where numbers can be missing, there are at most so many rows.
    """
    return newest_audit_id(tx), not leaves_gaps(tx)


def newest_place(tx: Tx, known: ReadUpTo | None = None) -> ReadUpTo | None:
    """None when the log is empty. It is `known` itself when nothing has been added since, because
    PostgreSQL also has a new state when others only end their transactions."""
    if known and audit_after(tx, known, 1) == []:
        return known
    newest = select(audit_log.c.id, audit_log.c.at).order_by(audit_log.c.id.desc()).limit(1)
    row = tx.execute(newest).first()
    return None if row is None else ReadUpTo(LogPlace(row.id, row.at), committed_now(tx))


def named_place(tx: Tx, name: str) -> ReadUpTo | None:
    """Takes any text. None when it is not the name of a place in this log, or of one that is so far
    back that reading on from it would take long."""
    parts = re.fullmatch("([0-9]{1,18})(?:-(.+))?", name, re.ASCII)
    if parts is None:
        return None
    newest, state = place_of(tx, int(parts[1])), parts[2] or ""
    return ReadUpTo(newest, state) if newest and was_committed_lately(tx, state) else None


def place_of(tx: Tx, id_: int) -> LogPlace | None:
    """None when there is no such row."""
    at = tx.scalar(select(audit_log.c.at).where(audit_log.c.id == id_))
    return None if at is None else LogPlace(id_, at)


def audit_after(tx: Tx, last: ReadUpTo, limit: int) -> list[tuple[int, AuditEntry]] | None:
    """Ids and entries of at most `limit` calls that were committed since, by their ids. When there
    are more, it says nothing about which of them these are.

    Returns None when the database was reset.
    """
    if place_of(tx, last.newest.id) != last.newest:
        return None
    rows = tx.execute(
        select(audit_log.c.id, *_audit_columns)
        .where(committed_after(last.newest.id, last.state))
        .order_by(in_order_of_writing(tx))
        .limit(limit)
    )
    return sorted(((row.id, AuditEntry(*row[1:])) for row in rows), key=itemgetter(0))


def successes_after(
    tx: Tx, last: ReadUpTo | None, tools: Collection[str]
) -> Sequence[AuditEntry] | None:
    """The calls of these tools that were committed since, by their ids. None means the start of the
    log.

    Returns None when the database was reset.
    """
    if last and place_of(tx, last.newest.id) != last.newest:
        return None
    return list_audit(
        tx,
        committed_after(last.newest.id, last.state) if last else true(),
        unindexed(audit_log.c.outcome) == "ok",
        audit_log.c.tool.in_(tools),
    )
