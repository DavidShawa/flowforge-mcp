"""Who may see which request, and every query that depends on it."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from typing import Literal

from sqlalchemy import ColumnElement, func, or_, select, true

from flowforge.audit_detail import read_detail
from flowforge.core.definition import Scalar
from flowforge.core.directory import UserId
from flowforge.core.state import InstanceId, TaskApproved, TaskRejected
from flowforge.store.database import Tx
from flowforge.store.instances import newest_first
from flowforge.store.schema import (
    audit_log,
    instances,
    process_versions,
    task_candidates,
    task_handovers,
    tasks,
)

Involvement = Literal["started_by_me", "waiting_for_me", "acted_on_by_me"]


@dataclass(frozen=True)
class Decision:
    instance_id: InstanceId
    status: Literal["approved", "rejected"]
    acted_by: UserId
    comment: str | None
    at: datetime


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


def _has_task(*where: ColumnElement[bool]) -> ColumnElement[bool]:
    """Instances with a task that has a candidate for which this holds."""
    return instances.c.id.in_(select(tasks.c.instance_id).join(task_candidates).where(*where))


def _transferred_by(user_id: UserId) -> ColumnElement[bool]:
    given_away = select(tasks.c.instance_id).join(task_handovers)
    return instances.c.id.in_(given_away.where(task_handovers.c.from_user == user_id))


def _awaits(user_id: UserId) -> ColumnElement[bool]:
    return _has_task(tasks.c.status == "pending", task_candidates.c.user_id == user_id)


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
        .order_by(*newest_first)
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
    rows = tx.execute(
        select(instances.c.id, audit_log.c.at, audit_log.c.detail)
        .join_from(audit_log, instances, audit_log.c.target_id == instances.c.id)
        .join(process_versions)
        .where(
            audit_log.c.target_type == "instance",
            audit_log.c.outcome == "ok",
            process_versions.c.process_key == process_key,
            instances.c.id != besides,
            _visible_to(viewer),
        )
        .order_by(audit_log.c.id.desc())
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
    return list(islice(decisions, limit))
