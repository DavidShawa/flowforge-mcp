"""What the audit log alone says about a request, and whether the stored state agrees with it."""

from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from typing import Literal

from sqlalchemy import func, or_

from flowforge.audit_detail import AuditDetail, read_whole_detail
from flowforge.core.definition import Scalar
from flowforge.core.directory import Directory, UserId
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.replay import ReplayFrame, differences, replay
from flowforge.core.state import (
    Approve,
    Command,
    Event,
    InstanceId,
    InstanceResubmitted,
    Notified,
    Reject,
    Resubmit,
    TaskApproved,
    TaskCreated,
    TaskRejected,
    TaskTransferred,
    Transfer,
)
from flowforge.store.audit import AuditEntry, list_audit
from flowforge.store.database import Tx, load_directory
from flowforge.store.instances import InstanceRecord, load_instances
from flowforge.store.schema import audit_log

START = "start_process_instance"
MOVES = (START, "approve_request", "reject_request", "resubmit_request", "transfer_task")

NO_START = "the log does not begin with its start"
UNREADABLE = "this version cannot read a row of its log"
OTHER_COMPANY = "the company has other people or roles now than when it ran"


@dataclass(frozen=True)
class History:
    """What the log says happened to one request."""

    applicant: UserId
    process_key: str
    version_no: int
    form: Mapping[str, Scalar] | None  # None when only the stored request knows its first form
    commands: tuple[Command, ...]
    events: tuple[tuple[Event, ...], ...]  # of the start, then of each command
    at: tuple[datetime, ...]  # when the start was called, then each command


@dataclass(frozen=True)
class Unverifiable:
    reason: str


@dataclass(frozen=True)
class Verdict:
    instance_id: InstanceId
    result: Literal["matched", "mismatched", "unverifiable"]
    reasons: tuple[str, ...] = ()
    form_from_log: bool = True  # False when the replay had to start from the stored form


def load_histories(
    tx: Tx, ids: Sequence[InstanceId]
) -> Mapping[InstanceId, History | Unverifiable]:
    rows: defaultdict[str | None, list[AuditEntry]] = defaultdict(list)
    for entry in list_audit(
        tx,
        audit_log.c.target_type == "instance",
        audit_log.c.target_id.in_(ids),
        audit_log.c.outcome == "ok",
        # A row with events moved the request, even when this version does not know its tool.
        or_(
            audit_log.c.tool.in_(MOVES),
            func.json_extract(audit_log.c.detail, "$.events").is_not(None),
        ),
    ):
        rows[entry.target_id].append(entry)
    return {id_: _history(rows[id_]) for id_ in ids}


def _history(rows: Sequence[AuditEntry]) -> History | Unverifiable:
    calls: list[tuple[AuditEntry, AuditDetail]] = []
    for entry in rows:
        detail = read_whole_detail(entry.detail)
        if detail is None:
            return Unverifiable(UNREADABLE)
        if not detail.is_replay:  # a repeated start did nothing
            calls.append((entry, detail))
    if not calls or calls[0][0].tool != START:
        return Unverifiable(NO_START)

    (started, first), *later = calls
    commands = [_command(entry, detail) for entry, detail in later]
    known = [command for command in commands if command is not None]
    if first.process_key is None or first.version_no is None or len(known) < len(commands):
        return Unverifiable(UNREADABLE)
    events = tuple(tuple(detail.events) for _, detail in calls)
    form: Mapping[str, Scalar] | None = first.form
    if form is None:  # Older code did not log it. The first resubmission says what it replaced.
        resubmitted = (e for es in events for e in es if isinstance(e, InstanceResubmitted))
        form = next((event.before for event in resubmitted), None)
    return History(
        started.actor_id,
        first.process_key,
        first.version_no,
        form,
        tuple(known),
        events,
        tuple(entry.at for entry, _ in calls),
    )


def _command(entry: AuditEntry, detail: AuditDetail) -> Command | None:
    """None when the row does not say what the command was."""
    match entry.tool, detail.events:
        case "approve_request", [TaskApproved(task_id=task_id), *_]:
            return Approve(task_id, entry.actor_id, detail.comment)
        case "reject_request", [TaskRejected(task_id=task_id), *_] if detail.comment is not None:
            return Reject(task_id, entry.actor_id, detail.comment)
        case "transfer_task", [TaskTransferred(task_id=task_id, receiver=receiver)]:
            return Transfer(task_id, entry.actor_id, receiver, detail.comment)
        case "resubmit_request", [InstanceResubmitted(after=form), *_]:
            return Resubmit(entry.actor_id, form)
    return None


def frames(record: InstanceRecord, history: History, directory: Directory) -> Iterator[ReplayFrame]:
    """Raises DomainError at a command that the engine refuses, after the frames before it."""
    form = record.state.form if history.form is None else history.form
    return replay(
        record.defn, directory, record.state.id, history.applicant, form, history.commands
    )


def verify_instances(tx: Tx, ids: Sequence[InstanceId]) -> list[Verdict]:
    """Replays each request and compares it with what is stored. Raises NOT_FOUND."""
    directory = load_directory(tx)
    histories = load_histories(tx, ids)
    return [
        _verdict(record, histories[record.state.id], directory)
        for record in load_instances(tx, ids)
    ]


def _verdict(
    record: InstanceRecord, history: History | Unverifiable, directory: Directory
) -> Verdict:
    id_ = record.state.id
    if isinstance(history, Unverifiable):
        return Verdict(id_, "unverifiable", (history.reason,))

    def mismatched(*reasons: str) -> Verdict:
        return Verdict(id_, "mismatched", reasons, history.form is not None)

    stored = record.state.applicant, record.version.process_key, record.version.version_no
    logged = history.applicant, history.process_key, history.version_no
    if stored != logged:
        return mismatched(f"it is stored as {stored}, and the log started it as {logged}")

    replayed = None
    replaying = frames(record, history, directory)
    for number, events in enumerate(history.events):
        what = f"command {number}" if number else "the start"
        try:
            frame = next(replaying)
        except DomainError as error:
            if error.code == ErrorCode.NO_ASSIGNEE:  # a call that succeeded had someone to ask
                return Verdict(id_, "unverifiable", (OTHER_COMPANY,))
            return mismatched(f"the engine refuses {what} of the log: {error.message}")
        if frame.events != events:
            if _asked_others(frame.events, events):
                return Verdict(id_, "unverifiable", (OTHER_COMPANY,))
            return mismatched(f"the replay of {what} gives other events than the log has")
        replayed = frame.after_state
    assert replayed is not None  # a history has at least its start
    if found := differences(record.state, replayed):
        return mismatched(*found)
    return Verdict(id_, "matched", (), history.form is not None)


def _asked_others(first: Collection[Event], second: Collection[Event]) -> bool:
    """Whether the request took the same way, and only the people that a step names differ."""
    ways, people = zip(*(_way_and_people(events) for events in (first, second)), strict=True)
    return bool(ways[0] == ways[1] and people[0] != people[1])


def _way_and_people(
    events: Collection[Event],
) -> tuple[list[object], dict[tuple[str, str], set[UserId]]]:
    """A step for everyone has one task for each person, so its tasks count as one."""
    way: list[object] = []
    people: defaultdict[tuple[str, str], set[UserId]] = defaultdict(set)
    for event in events:
        match event:
            case TaskCreated(node_id=node_id, candidates=asked):
                way.append(("asked", node_id))
                people["asked", node_id] |= asked
            case Notified(node_id=node_id, recipients=told):
                way.append(("told", node_id))
                people["told", node_id] |= told
            case _:
                way.append(event)
    return [step for step, _ in groupby(way)], people
