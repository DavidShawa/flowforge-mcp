"""The shapes that tools and the web layer both show: a request, its tasks, and an audit row."""

from collections.abc import Iterable
from dataclasses import asdict
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from flowforge.core.definition import Completion, Scalar, UserTask
from flowforge.core.describe import literal, resubmission_rule
from flowforge.core.directory import Directory
from flowforge.core.engine import handovers_of, rejected_task, standing_tasks
from flowforge.core.form import listed
from flowforge.core.state import Handover, InstanceState, InstanceStatus, Notified, TaskStatus
from flowforge.store import (
    AuditEntry,
    InstanceRecord,
    Outcome,
    Reminder,
    TargetType,
    Tx,
    load_notifications,
    load_reminders,
)

MAX_AUDIT_ROWS = 200


class OpenStep(BaseModel):
    node_id: str
    name: str
    completion: Completion  # whether one of `waiting_for` is enough
    approved_by: list[str]
    waiting_for: list[str]


class TransferView(BaseModel):
    from_user_id: str
    to_user_id: str
    comment: str | None  # a note to the person who received the task


class Standing(BaseModel):
    """The people at one step, by how their tasks stand now and in the order of those tasks."""

    approved_by: list[str]
    waiting_for: list[str]
    rejected_by: str | None
    cancelled_for: list[str]  # whom the rejection spared a decision
    transfers: list[TransferView]  # the last one of each task that was handed over


class TaskView(BaseModel):
    task_id: str
    node_id: str
    node_name: str
    round: int
    status: TaskStatus
    # Only there when it is true: the request has started again since this approval.
    approval_no_longer_counts: bool = Field(default=False, exclude_if=lambda gone: not gone)
    candidates: list[str]
    acted_by: str | None
    comment: str | None
    cancelled_by: str | None  # the id of the task whose rejection cancelled this one
    transfers: list[TransferView]  # of this task itself, oldest first
    inherited_transfers: list[TransferView]  # of the tasks it replaces, from earlier rounds


class ReturnView(BaseModel):
    task_id: str
    node_id: str
    node_name: str
    rejected_by: str
    comment: str
    on_resubmission: str  # whether the approvals start again
    next_step: str


class NotificationView(BaseModel):
    node_id: str
    node_name: str
    recipients: list[str]
    times_notified: int  # above 1 when the request started again and passed the step again


class ReminderView(BaseModel):
    reminded_at: datetime
    recipients: list[str]


class InstanceView(BaseModel):
    instance_id: str
    process_key: str
    process_name: str
    version_no: int
    applicant_id: str
    applicant_name: str
    status: InstanceStatus
    round: int  # starts at 1 and goes up with every resubmission
    approvals_count_from_round: int  # those of this round and later count, earlier ones do not
    last_resubmission: str | None  # whether it started the approvals again, and why
    returned: ReturnView | None  # why it went back to the applicant, while it is returned
    form: dict[str, Scalar]
    current_nodes: list[OpenStep]  # where an approver has to act
    tasks: list[TaskView]
    notifications: list[NotificationView]  # who has been told so far
    reminders: list[ReminderView]  # sent by the applicant, oldest first


class AuditRow(BaseModel):
    at: datetime
    actor_id: str
    tool: str
    target_type: TargetType | None
    target_id: str | None
    outcome: Outcome
    error_code: str | None
    detail: dict[str, Any] | None


def instance_view(
    tx: Tx, record: InstanceRecord, directory: Directory, upcoming: Iterable[Notified] = ()
) -> InstanceView:
    """`upcoming` is what the change that led to this record tells people, if it is not stored."""
    state, nodes = record.state, record.defn.nodes
    notified = load_notifications(tx, [state.id], {state.id: upcoming})
    return InstanceView(
        instance_id=state.id,
        process_key=record.version.process_key,
        process_name=record.version.definition.name,
        version_no=record.version.version_no,
        applicant_id=state.applicant,
        applicant_name=directory.users[state.applicant].name,
        status=state.status,
        round=state.round,
        approvals_count_from_round=state.path_from_round,
        last_resubmission=last_resubmission(record),
        returned=_return_view(record, directory) if state.status == "returned" else None,
        form=dict(state.form),
        current_nodes=open_steps(record),
        tasks=task_views(record),
        notifications=[
            NotificationView(
                node_id=sent.node_id,
                node_name=nodes[sent.node_id].name,
                recipients=sorted(sent.recipients),
                times_notified=sent.times,
            )
            for sent in notified[state.id]
        ],
        reminders=reminder_views(load_reminders(tx, state.id)),
    )


def task_views(record: InstanceRecord) -> list[TaskView]:
    state, nodes = record.state, record.defn.nodes
    return [
        TaskView(
            task_id=task.id,
            node_id=task.node_id,
            node_name=nodes[task.node_id].name,
            round=task.round,
            status=task.status,
            approval_no_longer_counts=task.status == "approved"
            and task.round < state.path_from_round,
            candidates=sorted(task.candidates),
            acted_by=task.acted_by,
            comment=task.comment,
            cancelled_by=task.cancelled_by,
            transfers=_transfer_views(handovers_of(state, task).own),
            inherited_transfers=_transfer_views(handovers_of(state, task).inherited),
        )
        for task in state.tasks
    ]


def _transfer_views(handovers: Iterable[Handover]) -> list[TransferView]:
    return [
        TransferView(
            from_user_id=handover.from_user,
            to_user_id=handover.to_user,
            comment=handover.comment,
        )
        for handover in handovers
    ]


def reminder_views(reminders: Iterable[Reminder]) -> list[ReminderView]:
    return [
        ReminderView(reminded_at=sent.at, recipients=sorted(sent.recipients)) for sent in reminders
    ]


def standing_at(state: InstanceState, node_id: str) -> Standing:
    tasks = standing_tasks(state, node_id)

    def asked(status: TaskStatus) -> list[str]:
        found = [sorted(task.candidates) for task in tasks if task.status == status]
        return list(dict.fromkeys(user_id for candidates in found for user_id in candidates))

    def acted(status: TaskStatus) -> list[str]:
        return [task.acted_by for task in tasks if task.status == status and task.acted_by]

    return Standing(
        approved_by=acted("approved"),
        waiting_for=asked("pending"),
        rejected_by=next(iter(acted("rejected")), None),
        cancelled_for=asked("cancelled"),
        transfers=_transfer_views(last for task in tasks for last in task.handovers[-1:]),
    )


def open_steps(record: InstanceRecord) -> list[OpenStep]:
    steps = []
    for node_id in dict.fromkeys(t.node_id for t in record.state.tasks if t.status == "pending"):
        node = record.defn.nodes[node_id]
        assert isinstance(node, UserTask)
        standing = standing_at(record.state, node_id)
        steps.append(
            OpenStep(
                node_id=node_id,
                name=node.name,
                completion=node.completion,
                approved_by=standing.approved_by,
                waiting_for=sorted(standing.waiting_for),
            )
        )
    return steps


def last_resubmission(record: InstanceRecord) -> str | None:
    """Whether it started the approvals again, and why. None before the first one."""
    state, definition = record.state, record.version.definition
    if state.round == 1:
        return None
    if state.started_again:
        # Only the audit log knows which of them have changed.
        deciding = listed(map(literal, definition.routing_fields))
        changed, look_up = f"a value that decides the path: {deciding}", ""
        if len(definition.routing_fields) > 1:
            changed = f"at least one of the values that decide the path: {deciding}"
            look_up = (
                " get_audit_log with this instance_id and tool resubmit_request shows what was "
                "changed."
            )
        asked = (
            "Everyone on the new path is asked, also those who had approved before."
            if any(task.round == state.round for task in state.tasks)
            else "The new path has no approval, so nobody is asked."
        )
        return (
            f"The approvals started again in round {state.round}, because the resubmission changed "
            f"{changed}.{look_up} No approval from an earlier round counts any more. {asked}"
        )
    why = (
        ", because no value that decides the path was changed"
        if definition.resubmission == "reroute"
        else ""
    )
    valid = (
        f"Approvals given since round {state.path_from_round}"
        if state.path_from_round > 1
        else "Approvals already given"
    )
    return (
        f"The approvals did not start again. The request continued where it was rejected{why}. "
        f"{valid} stay valid, and the path already taken was not chosen again."
    )


def _return_view(record: InstanceRecord, directory: Directory) -> ReturnView:
    state = record.state
    task = rejected_task(state)
    assert task.acted_by and task.comment
    return ReturnView(
        task_id=task.id,
        node_id=task.node_id,
        node_name=record.defn.nodes[task.node_id].name,
        rejected_by=task.acted_by,
        comment=task.comment,
        on_resubmission=resubmission_rule(record.version.definition),
        next_step=f"Only the applicant, {directory.users[state.applicant].name}, can continue this "
        "request. The comment says what is wrong with it, and on_resubmission says whether the "
        "approvals start again. Tell the applicant both. Once the applicant has decided what to "
        f"change, call resubmit_request with instance_id {state.id} and the whole form, including "
        "the values that stay the same.",
    )


def audit_row(entry: AuditEntry) -> AuditRow:
    return AuditRow(**asdict(entry))
