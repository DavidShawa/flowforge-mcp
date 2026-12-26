"""What an outside system has to hear. A row is written in the transaction of the notification that
it tells of, so a change that rolls back leaves none."""

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import NewType

from sqlalchemy import ColumnElement, func, insert, select, update

from flowforge.core.directory import UserId
from flowforge.core.state import InstanceId, Notified
from flowforge.store.database import Tx
from flowforge.store.schema import is_undelivered, outbox

DeliveryId = NewType("DeliveryId", str)

has_failed = outbox.c.next_try_at.is_(None)


@dataclass(frozen=True)
class Delivery:
    """One that a worker has claimed. Nobody else gets it before `claimed_until`."""

    id: DeliveryId
    instance_id: InstanceId
    node_id: str
    recipient_ids: tuple[UserId, ...]
    failures: int  # so far
    claimed_until: datetime


@dataclass(frozen=True)
class Undelivered:
    id: DeliveryId
    instance_id: InstanceId
    node_id: str
    created_at: datetime
    failures: int
    next_try_at: datetime | None  # None when it has failed for good
    last_error: str | None


def insert_delivery(tx: Tx, instance_id: InstanceId, notified: Notified) -> None:
    tx.execute(
        insert(outbox).values(
            # Random, because the receiver drops an id that it knows. A number would begin again
            # at 1 after a reset.
            id=str(uuid.uuid4()),
            instance_id=instance_id,
            node_id=notified.node_id,
            recipient_ids=sorted(notified.recipients),
        )
    )


def claim_delivery(tx: Tx, now: datetime, until: datetime) -> Delivery | None:
    """The one that has been due for the longest, and None when none is due. When its worker dies,
    it is due again at `until`.

    Two workers cannot claim the same row, because SQLite lets one transaction write at a time.
    A database with several writers has to lock the row that the inner query finds.
    """
    due = (
        select(outbox.c.id)
        .where(is_undelivered, outbox.c.next_try_at <= now)
        .order_by(outbox.c.next_try_at)
        .limit(1)
    )
    row = tx.execute(
        update(outbox)
        .where(outbox.c.id == due.scalar_subquery())
        .values(next_try_at=until)
        .returning(outbox)
    ).one_or_none()
    if row is None:
        return None
    return Delivery(
        row.id, row.instance_id, row.node_id, tuple(row.recipient_ids), row.failures, until
    )


def mark_delivered(tx: Tx, delivery_id: DeliveryId, at: datetime) -> None:
    """Also when the claim has run out: the receiver has it, whatever happened since."""
    tx.execute(
        update(outbox)
        .where(outbox.c.id == delivery_id, is_undelivered)
        .values(delivered_at=at, next_try_at=None, last_error=None)
    )


def mark_failed(tx: Tx, delivery: Delivery, error: str, next_try_at: datetime | None) -> None:
    """None gives up. Changes nothing when the claim has run out and another worker took it."""
    tx.execute(
        update(outbox)
        .where(outbox.c.id == delivery.id, outbox.c.next_try_at == delivery.claimed_until)
        .values(failures=delivery.failures + 1, next_try_at=next_try_at, last_error=error)
    )


def undelivered(tx: Tx, limit: int) -> tuple[list[Undelivered], int, int]:
    """Those that failed come first, then the oldest. With how many failed and how many wait."""
    rows = tx.execute(
        select(outbox)
        .where(is_undelivered)
        .order_by(has_failed.desc(), outbox.c.created_at)
        .limit(limit)
    )
    found = [
        Undelivered(
            row.id,
            row.instance_id,
            row.node_id,
            row.created_at,
            row.failures,
            row.next_try_at,
            row.last_error,
        )
        for row in rows
    ]

    def count(condition: ColumnElement[bool]) -> int:
        return tx.scalars(
            select(func.count()).select_from(outbox).where(is_undelivered, condition)
        ).one()

    return found, count(has_failed), count(~has_failed)


def send_again(tx: Tx, ids: Collection[str] | None, now: datetime) -> list[DeliveryId]:
    """Makes these due, or all of them with None, and says which. Only those that failed for good:
    another one is delivered, or a worker may be sending it right now."""
    chosen = has_failed if ids is None else has_failed & outbox.c.id.in_(ids)
    return list(
        tx.scalars(
            update(outbox)
            .where(is_undelivered, chosen)
            .values(next_try_at=now, failures=0)
            .returning(outbox.c.id)
        )
    )
