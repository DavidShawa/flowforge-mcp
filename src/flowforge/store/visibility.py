"""Who may see which request, and every query that depends on it."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from typing import Any, Literal

from sqlalchemy import CTE, ColumnElement, Select, Subquery, exists, func, or_, select, true, tuple_

from flowforge.audit_detail import read_detail
from flowforge.core.directory import UserId
from flowforge.core.state import InstanceId, TaskApproved, TaskId, TaskRejected
from flowforge.store.backends import is_or_in, unindexed
from flowforge.store.database import Tx
from flowforge.store.instances import newest_first
from flowforge.store.schema import (
    audit_log,
    instance_texts,
    instances,
    is_open,
    is_pending,
    process_versions,
    reminder_recipients,
    reminders,
    task_candidates,
    task_handovers,
    tasks,
)
from flowforge.store.texts import has_text

# When a step was decided on no more requests than this, their rows are looked up in the audit log
# one request at a time. Otherwise the end of the log soon has enough decisions.
FEW = 100

Involvement = Literal["started_by_me", "waiting_for_me", "acted_on_by_me"]


@dataclass(frozen=True)
class Decision:
    instance_id: InstanceId
    status: Literal["approved", "rejected"]
    acted_by: UserId
    comment: str | None
    at: datetime


def _visible_to(
    tx: Tx, viewer: UserId | None, only: InstanceId | None = None
) -> ColumnElement[bool]:
    """The one rule for who may see a request: its applicant and anyone who has or had a task on it.

    The viewer is None for an admin, who sees every request. With `only`, the rule is for that
    request alone, and looks at its few tasks instead of all that the viewer ever had.
    """
    if viewer is None:
        return true()
    is_applicant = instances.c.applicant_id == viewer
    candidate, giver = task_candidates.c.user_id, task_handovers.c.from_user
    if only is None:
        return is_or_in(
            tx,
            instances,
            is_applicant,
            _with_task(candidate == viewer),
            _with_handover(giver == viewer),
        )
    of_it = tasks.c.instance_id == only
    return or_(
        is_applicant,
        instances.c.id.in_(_with_task(of_it, unindexed(candidate) == viewer)),
        instances.c.id.in_(_with_handover(of_it, unindexed(giver) == viewer)),
    )


def _with_task(*where: ColumnElement[bool]) -> Select[Any]:
    """Instances with a task that has a candidate for which this holds."""
    return select(tasks.c.instance_id).join(task_candidates).where(*where)


def _with_handover(*where: ColumnElement[bool]) -> Select[Any]:
    """Instances with a task that was transferred, with a handover for which this holds."""
    return select(tasks.c.instance_id).join(task_handovers).where(*where)


def _waiting_for(user_id: UserId, *columns: ColumnElement[Any]) -> Select[Any]:
    """Of the pending tasks that list the user as a candidate.

    SQLite has to start with the pending tasks of everyone. Those are few, while the tasks that one
    person ever had grow with the years. Most people never had one, and for them it reads nothing.
    """
    held = unindexed(tasks.c.id) == task_candidates.c.task_id
    ever = task_candidates.alias()
    return (
        select(*columns)
        .join_from(tasks, task_candidates, held)
        .where(
            exists().where(ever.c.user_id == user_id),
            is_pending,
            task_candidates.c.user_id == user_id,
        )
    )


def _involves(user_id: UserId, involvement: Involvement) -> ColumnElement[bool]:
    match involvement:
        case "started_by_me":
            return instances.c.applicant_id == user_id
        case "waiting_for_me":
            return instances.c.id.in_(_waiting_for(user_id, tasks.c.instance_id))
        case "acted_on_by_me":
            decided = select(tasks.c.instance_id).where(tasks.c.acted_by == user_id)
            given_away = _with_handover(task_handovers.c.from_user == user_id)
            return or_(instances.c.id.in_(decided), instances.c.id.in_(given_away))


def is_visible(tx: Tx, instance_id: InstanceId, viewer: UserId | None) -> bool:
    visible = _visible_to(tx, viewer, only=instance_id)
    found = select(instances.c.id).where(instances.c.id == instance_id, visible)
    return tx.scalar(found) is not None


def ids_starting_with(tx: Tx, viewer: UserId | None, prefix: str, limit: int) -> list[InstanceId]:
    """Of the requests that the viewer may see, newest first. The case does not matter."""
    query = select(instances.c.id).where(_visible_to(tx, viewer))
    if prefix:
        query = query.where(instances.c.id.istartswith(prefix, autoescape=True))
    return list(tx.scalars(query.order_by(*newest_first(instances.c.id)).limit(limit)))


def find_instances(
    tx: Tx,
    user_id: UserId,
    viewer: UserId | None,
    *,
    status: str | None,
    process_key: str | None,
    involvement: Involvement | None,
    text: str,
    limit: int,
    after: InstanceId | None = None,
) -> tuple[list[InstanceId], int]:
    """Requests that the viewer may see, newest first, and how many match in total.

    The text can be in the id or in a value of the form. An empty one matches every request. With
    `after`, only those that come after this one in the list.
    """
    query = select(instances.c.id).where(_visible_to(tx, viewer))
    if status is not None:
        query = query.where(instances.c.status == status)
        if status != "completed":
            query = query.where(is_open)  # for its index
    if process_key is not None:
        query = query.join(process_versions).where(process_versions.c.process_key == process_key)
    if involvement is not None:
        query = query.where(_involves(user_id, involvement))
    if text:
        query = query.join(instance_texts).where(has_text(tx, text))
    # Without the hint, SQLite runs the whole query twice, once for the rows and once to count them.
    matches = query.cte("matches").prefix_with("MATERIALIZED")
    older: ColumnElement[bool] = true()
    if after is not None:
        older = tuple_(func.length(matches.c.id), matches.c.id) < tuple_(len(after), after)
    total = _count(matches)
    newest = (
        select(matches.c.id, total.c.total)
        .select_from(total.outerjoin(matches, older))
        .order_by(*newest_first(matches.c.id))
    )
    rows = tx.execute(newest.limit(limit)).all()
    return [row.id for row in rows if row.id is not None], rows[0].total


def _count(rows: CTE) -> Subquery:
    """One row, to join the page of a list to. So the total is there when the page is empty."""
    return select(func.count().label("total")).select_from(rows).subquery()


def tasks_awaiting(
    tx: Tx,
    user_id: UserId,
    limit: int,
    *,
    applicants: Collection[UserId] | None = None,
    process_key: str | None = None,
    after: TaskId | None = None,
) -> tuple[list[tuple[InstanceId, TaskId]], int]:
    """Pending tasks that list the user as a candidate, and how many there are in total.

    Those with a reminder come first, then those of the oldest requests. The age is that of the
    request, because only the audit log knows since when a task waits. With `after`, only those that
    come after this task, which has to exist but does not have to wait any more.
    """
    of_it = reminders.c.instance_id == tasks.c.instance_id
    reminded = (
        exists()
        .select_from(reminders.join(reminder_recipients))
        .where(of_it, reminder_recipients.c.task_id == tasks.c.id)
    )
    request = tasks.c.instance_id
    place = [
        (~reminded).label("not_reminded"),
        func.length(request).label("digits"),
        request,
        tasks.c.position,
    ]
    query = _waiting_for(user_id, tasks.c.id, *place)
    if applicants is not None or process_key is not None:
        query = query.join(instances, instances.c.id == request)
    if applicants is not None:
        query = query.where(unindexed(instances.c.applicant_id).in_(applicants))
    if process_key is not None:
        query = query.join(process_versions).where(process_versions.c.process_key == process_key)
    waiting = query.cte("waiting").prefix_with("MATERIALIZED")  # as in find_instances()
    order = [waiting.c[column.name] for column in place]
    later: ColumnElement[bool] = true()
    if after is not None:
        reached = tx.execute(select(*place).where(tasks.c.id == after)).one()
        later = tuple_(*order) > tuple_(*reached)
    total = _count(waiting)
    page = (
        select(waiting.c.instance_id, waiting.c.id, total.c.total)
        .select_from(total.outerjoin(waiting, later))
        .order_by(*order)
    )
    rows = tx.execute(page.limit(limit)).all()
    return [(row.instance_id, row.id) for row in rows if row.id is not None], rows[0].total


def _decided_on(tx: Tx, process_key: str, node_id: str, limit: int) -> Sequence[InstanceId]:
    """Requests of the process on which this step was approved or rejected, whoever may see them."""
    return tx.scalars(
        select(tasks.c.instance_id)
        .distinct()
        .select_from(tasks.join(instances).join(process_versions))
        .where(
            process_versions.c.process_key == process_key,
            tasks.c.node_id == node_id,
            tasks.c.status.in_(["approved", "rejected"]),
        )
        .limit(limit)
    ).all()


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

    They come from the audit log, because only that knows when a task was decided.
    """
    decided = _decided_on(tx, process_key, node_id, FEW + 1)
    # With its index, SQLite would collect the rows of every visible request and sort them, instead
    # of reading the log from its end until it has enough.
    target = unindexed(audit_log.c.target_id)
    from_log = audit_log.c.target_id.in_(decided) if len(decided) <= FEW else true()
    rows = tx.execute(
        select(instances.c.id, audit_log.c.at, audit_log.c.detail)
        .join_from(audit_log, instances, target == instances.c.id)
        .join(process_versions)
        .where(
            from_log,
            audit_log.c.target_type == "instance",
            audit_log.c.outcome == "ok",
            process_versions.c.process_key == process_key,
            instances.c.id != besides,
            _visible_to(tx, viewer),
        )
        .order_by(audit_log.c.id.desc())
        .execution_options(yield_per=FEW)  # or PostgreSQL would send all of them at once
    )
    decisions = (
        Decision(
            instance_id=row.id,
            status="approved" if isinstance(event, TaskApproved) else "rejected",
            acted_by=event.actor,
            comment=detail.comment,
            at=row.at,
        )
        for row in rows
        for detail in [read_detail(row.detail)]
        for event in detail.events
        if isinstance(event, TaskApproved | TaskRejected) and event.node_id == node_id
    )
    newest = list(islice(decisions, limit))
    rows.close()
    return newest
