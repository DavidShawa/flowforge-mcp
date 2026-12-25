"""What only resources show, and the completion of their arguments. Nothing here writes."""

from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from flowforge.audit_detail import AuditDetail, Change, read_detail
from flowforge.core.directory import Principal, UserId
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.state import (
    InstanceCompleted,
    InstanceReturned,
    InstanceStatus,
    Notified,
    TaskApproved,
    TaskCreated,
    TaskRejected,
    TaskTransferred,
)
from flowforge.store import (
    AuditEntry,
    InstanceRecord,
    Tx,
    ids_starting_with,
    load_directory,
    load_version,
    newest_successes,
    newest_versions,
)
from flowforge.usecases.authoring import VersionView, version_view
from flowforge.usecases.deciding import PendingApprovals, list_pending_approvals
from flowforge.usecases.done import Done
from flowforge.usecases.guards import (
    check_process_visible,
    sees_drafts,
    viewer_of,
    visible_instance,
    visible_processes,
    visible_versions,
)

MAX_PROCESSES = 100
MAX_EVENTS = 100
MAX_COMPLETIONS = 100  # the protocol allows no more

Action = Literal["started", "approved", "rejected", "transferred", "reminded", "resubmitted"]
# The tools that move a request on, or tell its approvers to.
ACTIONS: Mapping[str, Action] = {
    "start_process_instance": "started",
    "approve_request": "approved",
    "reject_request": "rejected",
    "transfer_task": "transferred",
    "remind_approvers": "reminded",
    "resubmit_request": "resubmitted",
}


class ProcessEntry(BaseModel):
    key: str
    name: str
    published_version: int | None
    draft_version: int | None  # only admins see drafts


class ProcessList(BaseModel):
    processes: list[ProcessEntry]  # in the order of their keys
    note: str | None


class StepPeople(BaseModel):
    step: str
    user_ids: list[str]


class TimelineEvent(BaseModel):
    at: datetime
    actor_id: str
    action: Action
    step: str | None  # of the task that was approved, rejected or transferred
    to: list[str]  # who received the task, or who was reminded
    comment: str | None
    form_changes: dict[str, Change] | None  # only for a resubmission
    then_asked: list[StepPeople]  # who got a task to approve because of this event
    then_notified: list[StepPeople]
    status: InstanceStatus  # of the request after this event


class Timeline(BaseModel):
    instance_id: str
    events: list[TimelineEvent]  # oldest first
    note: str | None


def list_processes(tx: Tx, principal: Principal) -> Done[ProcessList]:
    names = visible_processes(tx, principal)
    shown = dict(list(names.items())[:MAX_PROCESSES])
    versions = newest_versions(tx, shown.keys())
    note = None
    if len(names) > len(shown):
        note = (
            f"Only the first {MAX_PROCESSES} of {len(names)} processes are shown. get_process "
            "shows any other one by its key."
        )
    entries = [
        ProcessEntry(
            key=key,
            name=name,
            published_version=versions[key].get("published"),
            draft_version=versions[key].get("draft") if sees_drafts(principal) else None,
        )
        for key, name in shown.items()
    ]
    return Done(ProcessList(processes=entries, note=note))


def get_process_version(
    tx: Tx, principal: Principal, process_key: str, version_no: str
) -> Done[VersionView]:
    """The number is a text, as it is in a URI. One that is no number is one that does not exist."""
    check_process_visible(tx, principal, process_key)
    numbers = {str(number): number for number in visible_versions(tx, principal, process_key)}
    if version_no not in numbers:
        raise DomainError(
            ErrorCode.NOT_FOUND,
            f"Process '{process_key}' has no version '{version_no}' that you can see. The newest "
            f"one is {next(iter(numbers))}.",
        )
    version = load_version(tx, process_key, numbers[version_no])
    detail = AuditDetail(version_no=version.version_no)
    return Done(version_view(version), "process", process_key, detail)


def get_timeline(tx: Tx, principal: Principal, instance_id: str) -> Done[Timeline]:
    """For everyone whom get_instance shows the request."""
    record = visible_instance(tx, principal, instance_id)
    found = newest_successes(tx, record.state.id, ACTIONS.keys(), MAX_EVENTS + 1)
    note = None
    if len(found) > MAX_EVENTS:
        note = (
            f"Only the newest {MAX_EVENTS} events are shown. To look for an earlier one, call "
            "get_audit_log with this instance_id and one tool, such as transfer_task."
        )
    events = [_event(entry, record) for entry in found[-MAX_EVENTS:] if not _is_replay(entry)]
    view = Timeline(instance_id=record.state.id, events=events, note=note)
    return Done(view, "instance", instance_id)


def _is_replay(entry: AuditEntry) -> bool:
    return read_detail(entry.detail).is_replay


def _event(entry: AuditEntry, record: InstanceRecord) -> TimelineEvent:
    detail = read_detail(entry.detail)
    step, to = None, detail.recipients
    asked: defaultdict[str, set[str]] = defaultdict(set)
    notified: defaultdict[str, set[str]] = defaultdict(set)
    status: InstanceStatus = "running"
    for event in detail.events:
        match event:
            case TaskApproved(node_id=node_id) | TaskRejected(node_id=node_id):
                step = record.defn.nodes[node_id].name
            case TaskTransferred(node_id=node_id, receiver=receiver):
                step, to = record.defn.nodes[node_id].name, [receiver]
            case TaskCreated(node_id=node_id, candidates=candidates):
                asked[node_id] |= candidates
            case Notified(node_id=node_id, recipients=recipients):
                notified[node_id] |= recipients
            case InstanceReturned():
                status = "returned"
            case InstanceCompleted():
                status = "completed"

    def people(by_node: Mapping[str, set[str]]) -> list[StepPeople]:
        return [
            StepPeople(step=record.defn.nodes[node_id].name, user_ids=sorted(user_ids))
            for node_id, user_ids in by_node.items()
        ]

    return TimelineEvent(
        at=entry.at,
        actor_id=entry.actor_id,
        action=ACTIONS[entry.tool],
        step=step,
        to=to,
        comment=detail.comment,
        form_changes=detail.changes,
        then_asked=people(asked),
        then_notified=people(notified),
        status=status,
    )


def get_inbox(tx: Tx, principal: Principal, user_id: str) -> Done[PendingApprovals]:
    """The first page that list_pending_approvals gives that user, for them and for admins."""
    directory = load_directory(tx)
    if viewer_of(principal) not in (None, user_id) or user_id not in directory.users:
        raise DomainError(
            ErrorCode.NOT_FOUND,
            f"No inbox of a user '{user_id}' that you can see. Your own is "
            f"flowforge://users/{principal.user_id}/inbox. The tool list_pending_approvals has the "
            "same.",
        )
    inbox = list_pending_approvals(tx, directory.principal(UserId(user_id))).data
    if inbox.note is not None:  # it is for a caller of the tool, who can continue the list
        shown = len(inbox.items)
        note = (
            f"Only the first {shown} of {inbox.total_waiting} waiting tasks are shown. Only "
            f"{user_id} can get the next ones, by calling list_pending_approvals with after "
            f'"{inbox.items[-1].task_id}".'
        )
        inbox = inbox.model_copy(update={"note": note})
    return Done(inbox)


def complete(
    tx: Tx, principal: Principal, argument: str, prefix: str, filled: Mapping[str, str]
) -> tuple[list[str], bool]:
    """Values for an argument of this name, whatever has it, and whether there are more.

    Only what the caller could also find with a tool. `filled` has the arguments already chosen.
    """
    found: list[str] = []
    match argument:
        case "instance_id":
            found += ids_starting_with(tx, viewer_of(principal), prefix, MAX_COMPLETIONS + 1)
        case "process_key":
            found += visible_processes(tx, principal)
        case "version_no":
            key = filled.get("process_key", "")
            if key in visible_processes(tx, principal):
                found += [str(number) for number in visible_versions(tx, principal, key)]
    fitting = [value for value in found if value.casefold().startswith(prefix.casefold())]
    return fitting[:MAX_COMPLETIONS], len(fitting) > MAX_COMPLETIONS
