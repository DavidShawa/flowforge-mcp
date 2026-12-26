"""What people do with a request that is under way: its approvers, and its applicant."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from flowforge.audit_detail import AuditDetail, Change
from flowforge.core import engine
from flowforge.core.definition import Scalar
from flowforge.core.directory import Directory, Principal, UserId
from flowforge.core.engine import handovers_of, task_to_comment_on
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.form import parse_form
from flowforge.core.state import (
    Approve,
    Command,
    Event,
    InstanceResubmitted,
    InstanceState,
    Reject,
    Resubmit,
    Task,
    TaskId,
    Transfer,
    notified_in,
)
from flowforge.core.text import is_blank
from flowforge.store import (
    InstanceRecord,
    LockedInstance,
    Tx,
    insert_notifications,
    insert_reminder,
    load_directory,
    load_instances,
    load_reminders_of,
    recent_decisions,
    save_instance,
    tasks_awaiting,
)
from flowforge.usecases.done import Done
from flowforge.usecases.guards import (
    check_limit,
    check_task_visible,
    how_to_continue,
    instance_to_change,
    instance_with_task,
    instance_with_task_to_change,
    invalid_argument,
    viewer_of,
    visible_process,
)
from flowforge.views import InstanceView, OpenStep, instance_view, last_resubmission, open_steps

PRECEDENTS = 5
MAX_PENDING = 50

Resubmitted = Literal["approvals started again", "continued where it was rejected"]


class ReceivedFrom(BaseModel):
    user_id: str
    name: str
    comment: str | None


class PendingApproval(BaseModel):
    task_id: str
    node_name: str
    instance_id: str
    process_key: str
    process_name: str
    applicant_id: str
    applicant_name: str
    form: dict[str, Scalar]
    round: int
    # Only there after a resubmission.
    resubmitted: Resubmitted | None = Field(default=None, exclude_if=lambda how: how is None)
    transferred_to_you_by: ReceivedFrom | None  # None when the process itself chose you
    times_reminded: int  # how often the applicant asked for this task to be handled
    last_reminded_at: datetime | None


class PendingApprovals(BaseModel):
    items: list[PendingApproval]  # reminded ones first, then those of the oldest requests
    total_waiting: int  # of all that fit the filters, before and after these items too
    note: str | None


class ApprovalView(BaseModel):
    task_id: str
    node_name: str
    comment: str | None
    notified: list[str]
    form_fields_left_empty: list[str]
    instance: InstanceView


class RejectionView(BaseModel):
    task_id: str
    node_name: str
    comment: str
    form_fields_left_empty: list[str]
    instance: InstanceView


class TaskTransferView(BaseModel):
    task_id: str
    node_name: str
    from_user_id: str
    to_user_id: str
    comment: str | None
    instance: InstanceView


class ReminderSentView(BaseModel):
    instance_id: str
    reminded_at: datetime
    recipients: list[str]
    note: str


class EarlierComment(BaseModel):
    node_name: str
    round: int
    written_by: str
    written_when: Literal["approving", "rejecting", "transferring"]
    comment: str


class PrecedentView(BaseModel):
    instance_id: str
    decision: Literal["approved", "rejected"]
    decided_by: str
    decided_at: datetime
    comment: str | None


class CommentContextView(BaseModel):
    task_id: str
    instance_id: str
    process_name: str
    applicant_id: str
    applicant_name: str
    round: int
    approvals_count_from_round: int  # as in InstanceView: of this round and later
    last_resubmission: str | None
    form: dict[str, Scalar]
    form_fields_left_empty: list[str]
    step: OpenStep
    earlier_comments: list[EarlierComment]  # on this request, oldest first
    decisions_on_other_requests: list[PrecedentView]  # at the same step, newest first
    next_step: str


def list_pending_approvals(
    tx: Tx,
    principal: Principal,
    applicant: str | None = None,
    process_key: str | None = None,
    after: str | None = None,
    limit: int = 20,
) -> Done[PendingApprovals]:
    check_limit(limit, MAX_PENDING)
    if applicant is not None and is_blank(applicant):
        raise invalid_argument(
            "applicant",
            "applicant is blank. Give the id or a part of the name of a person, or leave applicant "
            "out to see the requests of everyone.",
        )
    if process_key is not None:
        visible_process(tx, principal, process_key)
    if after is not None:
        check_task_visible(tx, principal, TaskId(after))
    directory = load_directory(tx)
    found, total = tasks_awaiting(
        tx,
        principal.user_id,
        limit + 1,  # the last one only tells that there are more
        applicants=None if applicant is None else _people(directory, applicant),
        process_key=process_key,
        after=None if after is None else TaskId(after),
    )
    waiting = found[:limit]
    ids = [instance_id for instance_id, _ in waiting]
    reminders = load_reminders_of(tx, ids)
    items = []
    for (instance_id, task_id), record in zip(waiting, load_instances(tx, ids), strict=True):
        task = next(task for task in record.state.tasks if task.id == task_id)
        reminded = [sent.at for sent in reminders[instance_id] if task_id in sent.task_ids]
        items.append(
            PendingApproval(
                task_id=task_id,
                node_name=record.defn.nodes[task.node_id].name,
                instance_id=instance_id,
                process_key=record.version.process_key,
                process_name=record.version.definition.name,
                applicant_id=record.state.applicant,
                applicant_name=directory.users[record.state.applicant].name,
                form=dict(record.state.form),
                round=record.state.round,
                resubmitted=_resubmitted(record.state),
                transferred_to_you_by=_received_from(task, principal, directory),
                times_reminded=len(reminded),
                last_reminded_at=max(reminded, default=None),
            )
        )
    note = None
    if len(found) > limit:
        note = _more_waiting(total, limit, after, last=items[-1].task_id)
    elif total == 0 and (applicant is not None or process_key is not None):
        note = (
            "No waiting task fits these filters. Call this again without applicant and "
            "process_key to see all that wait."
        )
    elif after is not None:
        note = (
            f"The list of {total} waiting tasks ends here. A task that began to wait or got a "
            "reminder since your first call can be nearer its start."
        )
    return Done(PendingApprovals(items=items, total_waiting=total, note=note))


def _people(directory: Directory, text: str) -> list[UserId]:
    """Everyone whose name or id has the text in it."""
    wanted = text.strip().casefold()
    return [
        user.id
        for user in directory.users.values()
        if wanted in user.name.casefold() or wanted in user.id.casefold()
    ]


def _more_waiting(total: int, limit: int, after: str | None, last: str) -> str:
    shown = f"the first {limit}" if after is None else f"{limit}"
    return (
        f"Only {shown} of {total} waiting tasks are shown. "
        f"{how_to_continue(last, limit, MAX_PENDING)} To look for one task, set applicant or "
        'process_key, or call search_requests with involvement "waiting_for_me" and a text of its '
        "form. get_instance then has the task_id of a request that it finds."
    )


def _resubmitted(state: InstanceState) -> Resubmitted | None:
    if state.round == 1:
        return None
    return "approvals started again" if state.started_again else "continued where it was rejected"


def _received_from(task: Task, principal: Principal, directory: Directory) -> ReceivedFrom | None:
    received = [one for one in task.handovers if one.to_user == principal.user_id]
    if not received:
        return None
    giver = directory.users[received[-1].from_user]
    return ReceivedFrom(user_id=giver.id, name=giver.name, comment=received[-1].comment)


def approve_request(
    tx: Tx,
    principal: Principal,
    task_id: str,
    comment: str | None = None,
    *,
    rehearse: bool = False,
) -> Done[ApprovalView]:
    """`rehearse` gives the same result, and only reads."""
    command = Approve(TaskId(task_id), principal.user_id, _written(comment))
    acted = _act_on_task(tx, principal, command, rehearse=rehearse)
    view = ApprovalView(
        task_id=task_id,
        node_name=acted.node_name,
        comment=command.comment,
        notified=sorted({user for event in notified_in(acted.events) for user in event.recipients}),
        form_fields_left_empty=acted.form_fields_left_empty,
        instance=acted.instance,
    )
    return Done(view, "instance", acted.instance.instance_id, acted.detail)


def reject_request(
    tx: Tx, principal: Principal, task_id: str, comment: str, *, rehearse: bool = False
) -> Done[RejectionView]:
    """`rehearse` gives the same result, and only reads."""
    command = Reject(TaskId(task_id), principal.user_id, comment.strip())
    acted = _act_on_task(tx, principal, command, rehearse=rehearse)
    view = RejectionView(
        task_id=task_id,
        node_name=acted.node_name,
        comment=command.comment,
        form_fields_left_empty=acted.form_fields_left_empty,
        instance=acted.instance,
    )
    return Done(view, "instance", acted.instance.instance_id, acted.detail)


def transfer_task(
    tx: Tx, principal: Principal, task_id: str, to_user_id: str, comment: str | None = None
) -> Done[TaskTransferView]:
    receiver = UserId(to_user_id)
    command = Transfer(TaskId(task_id), principal.user_id, receiver, _written(comment))
    acted = _act_on_task(tx, principal, command)
    view = TaskTransferView(
        task_id=task_id,
        node_name=acted.node_name,
        from_user_id=command.actor,
        to_user_id=command.receiver,
        comment=command.comment,
        instance=acted.instance,
    )
    return Done(view, "instance", acted.instance.instance_id, acted.detail)


@dataclass(frozen=True)
class _Acted:
    """What approving, rejecting and transferring a task have in common."""

    instance: InstanceView
    node_name: str
    form_fields_left_empty: list[str]
    events: tuple[Event, ...]
    detail: AuditDetail


def _act_on_task(
    tx: Tx, principal: Principal, command: Approve | Reject | Transfer, *, rehearse: bool = False
) -> _Acted:
    find = instance_with_task if rehearse else instance_with_task_to_change
    record = find(tx, principal, command.task_id)
    instance, events = _applied(tx, record, command, rehearse=rehearse)
    return _Acted(
        instance=instance,
        node_name=next(t.node_name for t in instance.tasks if t.task_id == command.task_id),
        form_fields_left_empty=_left_empty(record),
        events=events,
        detail=AuditDetail(
            task_id=command.task_id,
            comment=command.comment,
            process_key=instance.process_key,
            version_no=instance.version_no,
            events=list(events),
        ),
    )


def remind_approvers(
    tx: Tx, principal: Principal, instance_id: str, now: Callable[[], datetime]
) -> Done[ReminderSentView]:
    """One reminder for everyone who holds a pending task of this request."""
    record = instance_to_change(tx, principal, instance_id)
    state = record.state
    _check_reminder(state, principal)
    pending = [task for task in state.tasks if task.status == "pending"]
    sent = insert_reminder(tx, record, now(), pending)
    view = ReminderSentView(
        instance_id=state.id,
        reminded_at=sent.at,
        recipients=sorted(sent.recipients),
        note="They see the reminder when they next call list_pending_approvals. No message leaves "
        "this server.",
    )
    detail = AuditDetail(
        process_key=record.version.process_key,
        version_no=record.version.version_no,
        recipients=view.recipients,
    )
    return Done(view, "instance", state.id, detail)


def _check_reminder(state: InstanceState, principal: Principal) -> None:
    if principal.user_id != state.applicant:
        raise DomainError(
            ErrorCode.PERMISSION_DENIED,
            f"Only the applicant can remind the approvers of {state.id}, and that is not the user "
            "you act for. Nothing was changed. get_instance shows who the applicant is.",
            {"instance_id": state.id, "actor": principal.user_id},
        )
    match state.status:
        case "running":
            return
        case "returned":
            reason = (
                "was rejected and waits for its applicant, the user you act for, so there is no "
                "approver to remind. get_instance shows what to correct, and resubmit_request "
                "sends it back to the approvers."
            )
        case "completed":
            reason = "is completed, so nobody has to act on it any more and nobody was reminded."
    raise DomainError(
        ErrorCode.INVALID_STATE,
        f"{state.id} {reason}",
        {"instance_id": state.id, "instance_status": state.status},
    )


def resubmit_request(
    tx: Tx, principal: Principal, instance_id: str, form: Mapping[str, Any]
) -> Done[InstanceView]:
    """The form is checked against the version that the request runs on."""
    record = instance_to_change(tx, principal, instance_id)
    # First, so that nobody is told to correct a form that could not be sent anyway.
    engine.check_resubmission(record.state, principal.user_id)
    parsed = parse_form(record.version.definition.form_fields, form)
    instance, events = _applied(tx, record, Resubmit(principal.user_id, parsed))
    [resubmitted] = [event for event in events if isinstance(event, InstanceResubmitted)]
    detail = AuditDetail(
        changes=_changes(resubmitted),
        process_key=instance.process_key,
        version_no=instance.version_no,
        events=list(events),
    )
    return Done(instance, "instance", instance_id, detail)


def _changes(resubmitted: InstanceResubmitted) -> dict[str, Change]:
    before, after = resubmitted.before, resubmitted.after
    return {
        name: Change(before=before.get(name), after=after.get(name))
        for name in dict.fromkeys([*before, *after])
        if before.get(name) != after.get(name)
    }


def _applied(
    tx: Tx, record: InstanceRecord, command: Command, *, rehearse: bool = False
) -> tuple[InstanceView, tuple[Event, ...]]:
    """The view is made before anything is saved, so a rehearsal gets the same one."""
    directory = load_directory(tx)
    state, events = engine.apply(record.defn, directory, record.state, command)
    changed = InstanceRecord(record.version, record.defn, state)
    view = instance_view(tx, changed, directory, notified_in(events))
    if not rehearse:
        if not isinstance(record, LockedInstance):
            raise RuntimeError(f"{state.id} was read without its lock, so it cannot be changed")
        save_instance(tx, record, state)
        insert_notifications(tx, state.id, notified_in(events))
    return view, events


def get_comment_context(tx: Tx, principal: Principal, task_id: str) -> Done[CommentContextView]:
    """What an agent needs to draft a comment. Nothing here writes one."""
    record = instance_with_task(tx, principal, TaskId(task_id))
    state = record.state
    task = task_to_comment_on(state, TaskId(task_id), principal.user_id)
    [step] = [step for step in open_steps(record) if step.node_id == task.node_id]
    decisions = recent_decisions(
        tx,
        viewer_of(principal),
        record.version.process_key,
        task.node_id,
        besides=state.id,
        limit=PRECEDENTS,
    )
    view = CommentContextView(
        task_id=task.id,
        instance_id=state.id,
        process_name=record.version.definition.name,
        applicant_id=state.applicant,
        applicant_name=load_directory(tx).users[state.applicant].name,
        round=state.round,
        approvals_count_from_round=state.path_from_round,
        last_resubmission=last_resubmission(record),
        form=dict(state.form),
        form_fields_left_empty=_left_empty(record),
        step=step,
        earlier_comments=_comments(record),
        decisions_on_other_requests=[
            PrecedentView(
                instance_id=decision.instance_id,
                decision=decision.status,
                decided_by=decision.acted_by,
                decided_at=decision.at,
                comment=decision.comment,
            )
            for decision in decisions
        ],
        next_step="Draft a comment and show it to the user. Pass it to approve_request or "
        "reject_request only after the user has agreed to that wording. The decision and the "
        "reason for a rejection are the user's, so ask for them. For an approval without a "
        "comment, leave comment out.",
    )
    return Done(view, "instance", state.id, AuditDetail(task_id=task.id))


def _comments(record: InstanceRecord) -> list[EarlierComment]:
    comments = []
    for task in record.state.tasks:
        name = record.defn.nodes[task.node_id].name
        for handover in handovers_of(record.state, task).own:
            if handover.comment:
                comments.append(
                    EarlierComment(
                        node_name=name,
                        round=task.round,
                        written_by=handover.from_user,
                        written_when="transferring",
                        comment=handover.comment,
                    )
                )
        if task.comment and task.acted_by:
            comments.append(
                EarlierComment(
                    node_name=name,
                    round=task.round,
                    written_by=task.acted_by,
                    written_when="approving" if task.status == "approved" else "rejecting",
                    comment=task.comment,
                )
            )
    return comments


def _left_empty(record: InstanceRecord) -> list[str]:
    fields = record.version.definition.form_fields
    return [field.name for field in fields if field.name not in record.state.form]


def _written(comment: str | None) -> str | None:
    """None for a comment in which nobody would see anything."""
    return None if comment is None or is_blank(comment) else comment.strip()
