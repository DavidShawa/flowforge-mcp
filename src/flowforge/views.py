"""The shapes that tools and the web layer both show: a request, its tasks, and an audit row."""

from collections.abc import Iterable
from dataclasses import asdict
from datetime import datetime
from typing import Any

from pydantic import BaseModel

from flowforge.core.definition import Completion, Scalar, UserTask
from flowforge.core.directory import Directory
from flowforge.core.engine import handovers_of, rejected_task
from flowforge.core.state import Handover, InstanceId, InstanceStatus, TaskStatus
from flowforge.store import (
    AuditEntry,
    InstanceRecord,
    Outcome,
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


class TaskView(BaseModel):
    task_id: str
    node_id: str
    node_name: str
    round: int
    status: TaskStatus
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
    next_step: str


class NotificationView(BaseModel):
    node_id: str
    node_name: str
    recipients: list[str]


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


def instance_view(tx: Tx, record: InstanceRecord, directory: Directory) -> InstanceView:
    state, nodes = record.state, record.defn.nodes
    return InstanceView(
        instance_id=state.id,
        process_key=record.version.process_key,
        process_name=record.version.definition.name,
        version_no=record.version.version_no,
        applicant_id=state.applicant,
        applicant_name=directory.users[state.applicant].name,
        status=state.status,
        round=state.round,
        returned=_return_view(record, directory) if state.status == "returned" else None,
        form=dict(state.form),
        current_nodes=open_steps(record),
        tasks=task_views(record),
        notifications=[
            NotificationView(
                node_id=sent.node_id,
                node_name=nodes[sent.node_id].name,
                recipients=sorted(sent.recipients),
            )
            for sent in load_notifications(tx, state.id)
        ],
        reminders=reminder_views(tx, state.id),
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


def reminder_views(tx: Tx, instance_id: InstanceId) -> list[ReminderView]:
    return [
        ReminderView(reminded_at=sent.at, recipients=sorted(sent.recipients))
        for sent in load_reminders(tx, instance_id)
    ]


def open_steps(record: InstanceRecord) -> list[OpenStep]:
    steps = []
    for node_id in dict.fromkeys(t.node_id for t in record.state.tasks if t.status == "pending"):
        node = record.defn.nodes[node_id]
        assert isinstance(node, UserTask)
        tasks = [task for task in record.state.tasks if task.node_id == node_id]
        pending = [task.candidates for task in tasks if task.status == "pending"]
        steps.append(
            OpenStep(
                node_id=node_id,
                name=node.name,
                completion=node.completion,
                approved_by=[t.acted_by for t in tasks if t.status == "approved" and t.acted_by],
                waiting_for=sorted(frozenset().union(*pending)),
            )
        )
    return steps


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
        next_step=f"Only the applicant, {directory.users[state.applicant].name}, can continue this "
        "request. The comment says what is wrong with it. Once the applicant has decided what to "
        f"change, call resubmit_request with instance_id {state.id} and the whole form, including "
        "the values that stay the same.",
    )


def audit_row(entry: AuditEntry) -> AuditRow:
    return AuditRow(**asdict(entry))
