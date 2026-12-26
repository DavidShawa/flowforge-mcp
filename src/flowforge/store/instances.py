"""Requests: their state, and what is kept beside it: notifications, reminders and start keys."""

import json
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from operator import itemgetter
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Select,
    String,
    Table,
    bindparam,
    delete,
    func,
    insert,
    select,
    update,
)

from flowforge.core.definition import Scalar, ValidatedDefinition
from flowforge.core.directory import UserId
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.state import Handover, InstanceId, InstanceState, Notified, Task, TaskId, Token
from flowforge.store.backends import (
    as_one_text,
    as_rows,
    lock_key,
    lock_rows,
    next_request_number,
    rows_from,
    upsert,
)
from flowforge.store.database import Tx
from flowforge.store.outbox import insert_delivery_if_used
from flowforge.store.processes import (
    VersionRecord,
    find_version,
    published_definition,
    version_from,
)
from flowforge.store.schema import (
    idempotency_keys,
    instance_routes,
    instances,
    notifications,
    process_versions,
    reminder_recipients,
    reminders,
    task_candidates,
    task_handovers,
    tasks,
    tokens,
)
from flowforge.store.texts import save_text

# The ids that `_ids()` passes, as rows for `in_()`. SQLite takes only so many parameters, so a long
# list has to be one of them.
_given = select(as_rows(bindparam("ids", type_=String)).table_valued("value").c.value)


def _ids(ids: Iterable[InstanceId]) -> dict[str, str]:
    return {"ids": json.dumps(list(ids))}


_NONE: Mapping[InstanceId, Iterable[Notified]] = {}
REQUEST_ID = re.compile(r"REQ-\d+")
TASK_ID = re.compile(r"(REQ-\d+)-T\d+")


@dataclass(frozen=True)
class InstanceRecord:
    version: VersionRecord
    defn: ValidatedDefinition
    state: InstanceState


@dataclass(frozen=True)
class LockedInstance(InstanceRecord):
    """A request that nobody else can change until the transaction ends, as it was read after that
    began. Only `lock_instance` and `lock_instance_of_task` make one, and whoever changes a stored
    request needs one, so nobody can change it from what they had read before."""


@dataclass(frozen=True)
class Reminder:
    """One nudge by the applicant, for every task that was pending then."""

    at: datetime
    task_ids: frozenset[TaskId]
    recipients: frozenset[UserId]


@dataclass(frozen=True)
class NotifiedSoFar(Notified):
    """A request that begins again at the start event can pass a step again, and notifies again."""

    times: int  # the most that any one of the recipients was notified


@dataclass(frozen=True)
class UsedKey:
    """What an idempotency key was first used for."""

    process_key: str
    form: Mapping[str, Scalar]
    instance_id: InstanceId


def newest_first(id_: ColumnElement[str]) -> tuple[ColumnElement[Any], ColumnElement[Any]]:
    """Length first, because REQ-10000 sorts before REQ-9999 as text."""
    return func.length(id_).desc(), id_.desc()


def newest_instances(tx: Tx, limit: int) -> tuple[list[InstanceId], int]:
    """Newest first, and how many there are in total."""
    newest = tx.scalars(select(instances.c.id).order_by(*newest_first(instances.c.id)).limit(limit))
    return list(newest), tx.scalars(select(func.count()).select_from(instances)).one()


def all_instances(tx: Tx) -> list[InstanceId]:
    """Oldest first."""
    return list(
        tx.scalars(select(instances.c.id).order_by(func.length(instances.c.id), instances.c.id))
    )


def next_instance_id(tx: Tx) -> InstanceId:
    """`REQ-0001`, `REQ-0002`, ..."""
    return InstanceId(f"REQ-{tx.scalars(select(next_request_number())).one():04d}")


def lock_instance(tx: Tx, instance_id: str) -> LockedInstance:
    """Raises NOT_FOUND."""
    if not lock_rows(tx, select(instances.c.id).where(instances.c.id == instance_id), instances):
        raise no_instance(instance_id)
    return _read_locked(tx, InstanceId(instance_id))


def lock_instance_of_task(tx: Tx, task_id: TaskId) -> LockedInstance | InstanceRecord:
    """Raises NOT_FOUND.

    Whoever waits for the lock while another call decides the task gets the request without it, and
    at once. All that is left for them is to be refused, and for that a plain read is enough: a
    decided task never changes again, and the request is read after it was decided.
    """
    of_it = select(instances.c.id).join(tasks).where(tasks.c.id == task_id)
    if lock_rows(tx, of_it, instances, needless=lambda: _is_decided(tx, task_id)):
        return _read_locked(tx, instance_of_task(tx, task_id))
    if _is_decided(tx, task_id):
        return load_instance(tx, instance_of_task(tx, task_id))
    raise no_task(task_id)


def _is_decided(tx: Tx, task_id: TaskId) -> bool:
    """Approved, rejected or cancelled. False when there is no such task."""
    decided = select(tasks.c.id).where(tasks.c.id == task_id, tasks.c.status != "pending")
    return tx.scalar(decided) is not None


def _read_locked(tx: Tx, instance_id: InstanceId) -> LockedInstance:
    record = load_instance(tx, instance_id)
    return LockedInstance(record.version, record.defn, record.state)


def _instance_values(state: InstanceState) -> dict[str, Any]:
    return {
        "applicant_id": state.applicant,
        "status": state.status,
        "form": dict(state.form),
        "round": state.round,
        "next_seq": state.next_seq,
    }


def insert_instance(tx: Tx, version_id: int, state: InstanceState) -> None:
    version = find_version(tx, process_versions.c.id == version_id)
    if version is None:
        raise DomainError(ErrorCode.NOT_FOUND, f"No process version with id {version_id}.")
    if version.status != "published":
        raise DomainError(ErrorCode.INVALID_STATE, "A draft version cannot be run.")
    tx.execute(
        insert(instances).values(id=state.id, version_id=version_id, **_instance_values(state))
    )
    save_text(tx, state.id, state.form)
    _save_route(tx, state)
    _save_tokens(tx, state, [])
    _save_tasks(tx, state, [])


def save_instance(tx: Tx, locked: LockedInstance, state: InstanceState) -> None:
    """Make the stored rows of the locked request equal to `state`."""
    if state.id != locked.state.id:
        raise ValueError(f"{locked.state.id} is locked, but the state is of {state.id}")
    tx.execute(update(instances).where(instances.c.id == state.id).values(_instance_values(state)))
    save_text(tx, state.id, state.form)
    _save_route(tx, state)
    _save_tokens(tx, state, _load_tokens(tx, [state.id])[state.id])
    _save_tasks(tx, state, _load_tasks(tx, [state.id])[state.id])


def _save_route(tx: Tx, state: InstanceState) -> None:
    """The round only ever goes up, so a request that has no row yet needs none."""
    if state.path_from_round > 1:
        upsert(tx, instance_routes, instance_id=state.id, path_from_round=state.path_from_round)


def _save_tokens(tx: Tx, state: InstanceState, stored: Sequence[Token]) -> None:
    if list(state.tokens) != stored:
        rows = [
            asdict(token) | {"instance_id": state.id, "position": position}
            for position, token in enumerate(state.tokens)
        ]
        _replace(tx, tokens.c.instance_id == state.id, tokens, rows)


def _save_tasks(tx: Tx, state: InstanceState, stored: Sequence[Task]) -> None:
    """Writes only what differs from the stored tasks, because a command changes few of them."""
    before = {task.id: (position, task) for position, task in enumerate(stored)}
    if dropped := before.keys() - {task.id for task in state.tasks}:
        raise ValueError(f"tasks are never deleted, but the state lacks {sorted(dropped)}")
    for position, task in enumerate(state.tasks):
        old_position, old = before.get(task.id, (None, None))
        if old == task and old_position == position:
            continue
        values = asdict(task) | {"instance_id": state.id, "position": position}
        del values["candidates"], values["handovers"]
        if old is None:
            tx.execute(insert(tasks).values(values))
        else:
            del values["id"]  # or SQLite reads whole tables for rows that refer to it
            tx.execute(update(tasks).where(tasks.c.id == task.id).values(values))
        if old is None or old.candidates != task.candidates:
            people = [{"task_id": task.id, "user_id": user_id} for user_id in task.candidates]
            _replace(tx, task_candidates.c.task_id == task.id, task_candidates, people)
        if old is None or old.handovers != task.handovers:
            handovers = [
                asdict(handover) | {"task_id": task.id, "position": number}
                for number, handover in enumerate(task.handovers)
            ]
            _replace(tx, task_handovers.c.task_id == task.id, task_handovers, handovers)


def _replace(
    tx: Tx, old: ColumnElement[bool], table: Table, rows: Sequence[Mapping[str, Any]]
) -> None:
    tx.execute(delete(table).where(old))
    if rows:
        tx.execute(insert(table), rows)


def load_instances(tx: Tx, ids: Sequence[InstanceId]) -> list[InstanceRecord]:
    """In the order of the ids. Raises NOT_FOUND.

    The number of statements is the same for one request and for thousands.
    """
    path_from_round = func.coalesce(instance_routes.c.path_from_round, 1).label("path_from_round")
    asked = (
        select(instances, path_from_round)
        .select_from(instances.outerjoin(instance_routes))
        .where(instances.c.id.in_(_given))
    )
    rows = {row.id: row for row in tx.execute(asked, _ids(ids))}
    if unknown := [id_ for id_ in ids if id_ not in rows]:
        raise no_instance(unknown[0])
    used = process_versions.c.id.in_({row.version_id for row in rows.values()})
    versions = {
        row.id: version_from(row) for row in tx.execute(select(process_versions).where(used))
    }
    definitions = {id_: published_definition(version) for id_, version in versions.items()}
    tokens_of, tasks_of = _load_tokens(tx, ids), _load_tasks(tx, ids)
    return [
        InstanceRecord(
            versions[row.version_id],
            definitions[row.version_id],
            InstanceState(
                id=row.id,
                applicant=row.applicant_id,
                form=row.form,
                status=row.status,
                round=row.round,
                next_seq=row.next_seq,
                tokens=tuple(tokens_of[row.id]),
                tasks=tuple(tasks_of[row.id]),
                path_from_round=row.path_from_round,
            ),
        )
        for row in (rows[id_] for id_ in ids)
    ]


def load_instance(tx: Tx, instance_id: InstanceId) -> InstanceRecord:
    """Raises NOT_FOUND."""
    [record] = load_instances(tx, [instance_id])
    return record


# Built once, because building one takes longer than running them for one request.
_tokens, _tasks, _notifications = (
    select(as_one_text(table.c)).where(table.c.instance_id.in_(_given))
    for table in (tokens, tasks, notifications)
)
_candidates, _handovers = (
    select(as_one_text(table.c)).join_from(table, tasks).where(tasks.c.instance_id.in_(_given))
    for table in (task_candidates, task_handovers)
)


def _rows(tx: Tx, query: Select[str], ids: Sequence[InstanceId]) -> list[dict[str, Any]]:
    return rows_from(tx.execute(query, _ids(ids)).scalar_one())


def _load_tokens(tx: Tx, ids: Sequence[InstanceId]) -> Mapping[InstanceId, list[Token]]:
    found: defaultdict[InstanceId, list[Token]] = defaultdict(list)
    for row in sorted(_rows(tx, _tokens, ids), key=itemgetter("position")):
        found[row["instance_id"]].append(Token(row["id"], row["node_id"], row["arrived_via"]))
    return found


def _load_tasks(tx: Tx, ids: Sequence[InstanceId]) -> Mapping[InstanceId, list[Task]]:
    candidates: defaultdict[TaskId, set[UserId]] = defaultdict(set)
    for row in _rows(tx, _candidates, ids):
        candidates[row["task_id"]].add(row["user_id"])
    handovers: defaultdict[TaskId, list[Handover]] = defaultdict(list)
    for row in sorted(_rows(tx, _handovers, ids), key=itemgetter("position")):
        handovers[row["task_id"]].append(Handover(row["from_user"], row["to_user"], row["comment"]))
    found: defaultdict[InstanceId, list[Task]] = defaultdict(list)
    for row in sorted(_rows(tx, _tasks, ids), key=itemgetter("position")):
        found[row["instance_id"]].append(
            Task(
                id=row["id"],
                token_id=row["token_id"],
                node_id=row["node_id"],
                round=row["round"],
                candidates=frozenset(candidates[row["id"]]),
                status=row["status"],
                acted_by=row["acted_by"],
                comment=row["comment"],
                cancelled_by=row["cancelled_by"],
                handovers=tuple(handovers[row["id"]]),
            )
        )
    return found


def instance_of_task(tx: Tx, task_id: TaskId) -> InstanceId:
    """Raises NOT_FOUND."""
    instance_id: InstanceId | None = tx.scalar(
        select(tasks.c.instance_id).where(tasks.c.id == task_id)
    )
    if instance_id is None:
        raise no_task(task_id)
    return instance_id


def candidates_of(tx: Tx, ids: Collection[TaskId]) -> set[UserId]:
    """Everyone who is or was last asked to act on one of these tasks."""
    asked = select(task_candidates.c.user_id).where(task_candidates.c.task_id.in_(ids))
    return set(tx.scalars(asked))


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


def no_task(task_id: str) -> DomainError:
    """Also for a task that the caller may not see, so it must not depend on what is stored."""
    message = f"No task with id '{task_id}'. "
    if REQUEST_ID.fullmatch(task_id):
        message += "That is the form of a request id. "
    message += "list_pending_approvals and get_instance have the task ids."
    return DomainError(ErrorCode.NOT_FOUND, message)


def insert_notifications(tx: Tx, instance_id: InstanceId, events: Iterable[Notified]) -> None:
    """With what an outside system has to hear of them, if there is one."""
    for notified in events:
        if notified.recipients:
            insert_delivery_if_used(tx, instance_id, notified)
        for recipient in sorted(notified.recipients):
            tx.execute(
                insert(notifications).values(
                    instance_id=instance_id, node_id=notified.node_id, recipient_id=recipient
                )
            )


def count_notifications(
    tx: Tx, ids: Sequence[InstanceId]
) -> Mapping[InstanceId, dict[str, Counter[UserId]]]:
    """Of each request, by node, how many times each person was notified. The nodes are in the order
    in which they first notified someone."""
    recipients: dict[InstanceId, dict[str, Counter[UserId]]] = {
        id_: defaultdict(Counter) for id_ in ids
    }
    for row in sorted(_rows(tx, _notifications, ids), key=itemgetter("id")):
        recipients[row["instance_id"]][row["node_id"]][row["recipient_id"]] += 1
    return recipients


def load_notifications(
    tx: Tx, ids: Sequence[InstanceId], upcoming: Mapping[InstanceId, Iterable[Notified]] = _NONE
) -> Mapping[InstanceId, Sequence[NotifiedSoFar]]:
    """Of each request, in the order in which its steps first notified someone. `upcoming` counts
    as if insert_notifications() had stored it."""
    counts = count_notifications(tx, ids)
    for id_, events in upcoming.items():
        for notified in events:
            if notified.recipients:
                counts[id_].setdefault(notified.node_id, Counter()).update(notified.recipients)
    return {
        id_: [
            NotifiedSoFar(node_id, frozenset(people), max(people.values()))
            for node_id, people in by_node.items()
        ]
        for id_, by_node in counts.items()
    }


def insert_reminder(
    tx: Tx, locked: LockedInstance, at: datetime, pending: Iterable[Task]
) -> Reminder:
    """One reminder for everyone who holds one of these tasks of the request."""
    reminder_id = tx.scalar(
        insert(reminders).values(instance_id=locked.state.id, at=at).returning(reminders.c.id)
    )
    held = [(task.id, user_id) for task in pending for user_id in sorted(task.candidates)]
    for task_id, user_id in held:
        tx.execute(
            insert(reminder_recipients).values(
                reminder_id=reminder_id, task_id=task_id, user_id=user_id
            )
        )
    return Reminder(at, frozenset(t for t, _ in held), frozenset(u for _, u in held))


def load_reminders(tx: Tx, instance_id: InstanceId) -> Sequence[Reminder]:
    """Oldest first."""
    return load_reminders_of(tx, [instance_id])[instance_id]


def load_reminders_of(tx: Tx, ids: Sequence[InstanceId]) -> Mapping[InstanceId, Sequence[Reminder]]:
    """Of each request, oldest first."""
    sent: dict[int, tuple[InstanceId, datetime]] = {}
    held: defaultdict[int, list[tuple[TaskId, UserId]]] = defaultdict(list)
    for row in tx.execute(
        select(reminders, reminder_recipients)
        .join(reminder_recipients)
        .where(reminders.c.instance_id.in_(_given))
        .order_by(reminders.c.id),
        _ids(ids),
    ):
        sent[row.id] = row.instance_id, row.at
        held[row.id].append((row.task_id, row.user_id))
    found: dict[InstanceId, list[Reminder]] = {id_: [] for id_ in ids}
    for id_, (instance_id, at) in sent.items():
        task_ids, recipients = zip(*held[id_], strict=True)
        found[instance_id].append(Reminder(at, frozenset(task_ids), frozenset(recipients)))
    return found


def lock_and_find_key(tx: Tx, user_id: UserId, key: str) -> UsedKey | None:
    """Of two calls with the same new key, the second one waits and then finds what the first one
    has created."""
    lock_key(tx, user_id, key)
    return find_key(tx, user_id, key)


def find_key(tx: Tx, user_id: UserId, key: str) -> UsedKey | None:
    row = tx.execute(
        select(idempotency_keys).where(
            idempotency_keys.c.user_id == user_id, idempotency_keys.c.key == key
        )
    ).one_or_none()
    return UsedKey(row.process_key, row.form, row.instance_id) if row else None


def insert_key(tx: Tx, user_id: UserId, key: str, used: UsedKey) -> None:
    tx.execute(insert(idempotency_keys).values(asdict(used) | {"user_id": user_id, "key": key}))
