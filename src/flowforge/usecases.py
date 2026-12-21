"""One function per tool. Each runs inside the caller's transaction and never commits."""

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Annotated, Any, Generic, Literal, TypeVar, get_args

from pydantic import BaseModel, Field

from flowforge.core import engine
from flowforge.core.definition import (
    Applicant,
    ApplicantManager,
    Condition,
    EndEvent,
    ExclusiveGateway,
    FormField,
    Node,
    ParallelGateway,
    ProcessDefinition,
    RecipientRule,
    RoleRule,
    Scalar,
    SendTask,
    SequenceFlow,
    StartEvent,
    UserRule,
    UserTask,
    ValidatedDefinition,
    parse_definition,
)
from flowforge.core.directory import Directory, Principal, Role, UserId
from flowforge.core.engine import (
    Approve,
    Command,
    Event,
    FlowTaken,
    Handover,
    InstanceId,
    Notified,
    Reject,
    Resubmit,
    Task,
    TaskCreated,
    TaskId,
    Transfer,
    handovers_of,
    open_task,
    rejected_task,
)
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.form import parse_form
from flowforge.core.text import is_blank, is_readable
from flowforge.core.validation import Issue, validate
from flowforge.examples import load_example
from flowforge.policy import POLICY
from flowforge.store import (
    InstanceRecord,
    Involvement,
    Outcome,
    ProcessRecord,
    Tx,
    UsedKey,
    VersionRecord,
    draft_of,
    find_instances,
    find_key,
    insert_draft,
    insert_instance,
    insert_key,
    insert_notifications,
    insert_process,
    insert_reminder,
    instance_of_task,
    instances_awaiting,
    is_visible,
    load_directory,
    load_instance,
    load_notifications,
    load_process,
    load_reminders,
    next_instance_id,
    no_instance,
    no_task,
    process_names,
    publish_draft,
    recent_decisions,
    replace_draft,
    save_instance,
    search_audit,
)

DEFINITION_RULES = (
    "Exclusive branches must meet at one node before a parallel fork. A parallelGateway with "
    "several incoming and several outgoing flows is refused, and so is a parallelGateway that "
    "joins exclusive branches, because only one of them ever arrives. Let the branches meet at "
    "the next userTask or sendTask, or at an exclusiveGateway whose only outgoing flow is its "
    "default_flow, and lead that node to the fork. A condition may only read a required form "
    "field, so that nobody can avoid a step by leaving the field out. For a step that is needed "
    "in either of two cases, one exclusiveGateway is enough: lead one flow per case to that step, "
    "each with its own condition. Nobody can approve their own request. The applicant is left out "
    "of the approvers of every step, and a request with a step that nobody else can approve is "
    "refused at the start. When an assignee names a role, one person with that role is enough to "
    "approve the step. If every one of them has to approve, set completion to 'all' on that "
    "userTask. An approver can transfer their task to any other user except the applicant, so the "
    "person who decides does not always fit the assignee rule. Do not add steps or branches for a "
    "rejection. Every approver can reject, which sends the request back to its applicant to "
    "correct and resubmit. Set min on a number field when smaller values make no sense. An amount "
    "of money that has to be above zero takes a min of 0.01."
)

OPERATOR_SIGNS: Mapping[str, str] = {
    "eq": "=",
    "ne": "!=",
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
    "in": "in",
}

NODE_KINDS: Mapping[str, str] = {
    "startEvent": "start",
    "userTask": "approval",
    "sendTask": "notification",
    "exclusiveGateway": "choice",
    "endEvent": "end",
}

MAX_FOUND = 50
MAX_AUDIT_ROWS = 200
MAX_KEY_LENGTH = 200
PRECEDENTS = 5

InstanceStatus = Literal["running", "returned", "completed"]


class ValidationReport(BaseModel):
    valid: bool
    issues: list[Issue]


class DraftView(BaseModel):
    process_key: str
    name: str
    version_no: int
    validation: ValidationReport


class VersionView(BaseModel):
    version_no: int
    status: Literal["draft", "published"]
    outline: list[str]  # one readable line per flow, conditions included
    definition: ProcessDefinition


class ProcessView(BaseModel):
    key: str
    name: str
    current: VersionView | None
    draft: VersionView | None  # only admins see drafts


class PublishView(BaseModel):
    process_key: str
    name: str
    version_no: int
    replaces_version: int | None
    form: list[str]  # one readable line per field
    outline: list[str]
    removed: list[str]  # lines of the replaced version that this one no longer has
    added: list[str]
    definition_sha256: str  # ties a confirmation to the exact definition


class DefinitionSchemaView(BaseModel):
    json_schema: dict[str, Any]
    example: ProcessDefinition
    roles: list[str]


class OpenStep(BaseModel):
    node_id: str
    name: str
    completion: Literal["any", "all"]  # whether one of `waiting_for` is enough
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
    status: Literal["pending", "approved", "rejected", "cancelled"]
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
    status: Literal["running", "returned", "completed"]
    round: int  # starts at 1 and goes up with every resubmission
    returned: ReturnView | None  # why it went back to the applicant, while it is returned
    form: dict[str, Scalar]
    current_nodes: list[OpenStep]  # where an approver has to act
    tasks: list[TaskView]
    notifications: list[NotificationView]  # who has been told so far
    reminders: list[ReminderView]  # sent by the applicant, oldest first


class StartedView(InstanceView):
    is_replay: bool = Field(
        description="True when the idempotency_key was used before. Then this call created nothing."
    )
    replay_note: str | None


class ReceivedFrom(BaseModel):
    user_id: str
    name: str
    comment: str | None


class PendingApproval(BaseModel):
    task_id: str
    node_name: str
    instance_id: str
    process_name: str
    applicant_name: str
    form: dict[str, Scalar]
    transferred_to_you_by: ReceivedFrom | None  # None when the process itself chose you
    times_reminded: int  # how often the applicant asked for this task to be handled
    last_reminded_at: datetime | None


class PendingApprovals(BaseModel):
    items: list[PendingApproval]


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


class FoundRequest(BaseModel):
    instance_id: str
    process_key: str
    process_name: str
    applicant_id: str
    applicant_name: str
    status: InstanceStatus
    round: int
    waits_at: list[str]  # names of the steps that wait for an approval
    waits_for: list[str]  # ids of the people who can act now


class FoundRequests(BaseModel):
    requests: list[FoundRequest]  # newest first
    total_matches: int  # with those that the limit left out
    note: str | None


class AuditRow(BaseModel):
    at: datetime
    actor_id: str
    tool: str
    target_type: Literal["process", "instance", "task"] | None
    target_id: str | None
    outcome: Outcome
    error_code: str | None
    detail: dict[str, Any] | None


class AuditRows(BaseModel):
    rows: list[AuditRow]  # newest first
    total_matches: int  # with those that the limit left out
    note: str | None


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
    form: dict[str, Scalar]
    form_fields_left_empty: list[str]
    step: OpenStep
    earlier_comments: list[EarlierComment]  # on this request, oldest first
    decisions_on_other_requests: list[PrecedentView]  # at the same step, newest first
    next_step: str


class PathNode(BaseModel):
    node_id: str
    name: str
    comes_after: list[str]  # node ids. Branches between a fork and its join run in parallel


class PathMark(PathNode):
    kind: Literal["start", "fork", "join", "end"]


class PathApproval(PathNode):
    kind: Literal["approval"] = "approval"
    approvers: list[str]
    completion: Literal["any", "all"]  # whether one of `approvers` is enough


class PathChoice(PathNode):
    kind: Literal["choice"] = "choice"
    leads_to: str  # the node id at the end of the branch that is taken
    reason: str


class PathNotification(PathNode):
    kind: Literal["notification"] = "notification"
    recipients: list[str]


class SimulationView(BaseModel):
    process_key: str
    process_name: str
    version_no: int
    version_status: Literal["draft", "published"]
    applicant_id: str
    form: dict[str, Scalar]
    path: list[
        Annotated[
            PathMark | PathApproval | PathChoice | PathNotification, Field(discriminator="kind")
        ]
    ]
    note: str


T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class Done(Generic[T]):
    """A result plus what the audit row needs. `detail` must be JSON-safe."""

    data: T
    target_type: Literal["process", "instance", "task"] | None = None
    target_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


def create_process(tx: Tx, principal: Principal, definition: Mapping[str, Any]) -> Done[DraftView]:
    """Malformed JSON is INVALID_INPUT. A well-formed but invalid draft is saved and reported."""
    return _saved_draft(tx, insert_process(tx, parse_definition(definition)))


def update_process_draft(
    tx: Tx, principal: Principal, process_key: str, definition: Mapping[str, Any]
) -> Done[DraftView]:
    """The key inside the definition must equal `process_key`."""
    parsed = parse_definition(definition)
    if parsed.key != process_key:
        message = f"The definition has the key '{parsed.key}', but the process is '{process_key}'."
        raise DomainError(
            ErrorCode.INVALID_INPUT, message, {"issues": [{"path": ["key"], "message": message}]}
        )
    _visible_process(tx, principal, process_key)
    return _saved_draft(tx, replace_draft(tx, parsed))


def validate_process(tx: Tx, principal: Principal, process_key: str) -> Done[ValidationReport]:
    """Validates the draft."""
    draft = draft_of(_visible_process(tx, principal, process_key))
    report = _report(draft.definition, load_directory(tx))
    detail = {"version_no": draft.version_no, "valid": report.valid}
    return Done(report, "process", process_key, detail)


def publish_process(tx: Tx, principal: Principal, process_key: str) -> Done[PublishView]:
    """VALIDATION_FAILED carries `details.issues`."""
    process = _visible_process(tx, principal, process_key)
    _check_draft(draft_of(process), load_directory(tx))
    published = publish_draft(tx, process_key)
    after = Counter(_description(published.definition))
    before = Counter(_description(process.current.definition)) if process.current else after
    view = PublishView(
        process_key=process_key,
        name=published.definition.name,
        version_no=published.version_no,
        replaces_version=process.current.version_no if process.current else None,
        form=_form_lines(published.definition),
        outline=_outline(published.definition),
        removed=list((before - after).elements()),
        added=list((after - before).elements()),
        definition_sha256=_sha256(published.definition),
    )
    detail = view.model_dump(include={"version_no", "replaces_version", "definition_sha256"})
    return Done(view, "process", process_key, detail)


def create_draft_from_published(tx: Tx, principal: Principal, process_key: str) -> Done[DraftView]:
    current = _visible_process(tx, principal, process_key).current
    if current is None:
        raise _nothing_published(process_key)
    return _saved_draft(tx, insert_draft(tx, current.definition))


def get_process(tx: Tx, principal: Principal, process_key: str) -> Done[ProcessView]:
    """A process that has only a draft is NOT_FOUND for anyone but an admin."""
    process = _visible_process(tx, principal, process_key)
    view = ProcessView(
        key=process.key,
        name=process.name,
        current=_version_view(process.current) if process.current else None,
        draft=_version_view(process.draft)
        if process.draft and Role.ADMIN in principal.roles
        else None,
    )
    return Done(view, "process", process_key)


def get_definition_schema(tx: Tx, principal: Principal) -> Done[DefinitionSchemaView]:
    return Done(
        DefinitionSchemaView(
            json_schema={"description": DEFINITION_RULES} | ProcessDefinition.model_json_schema(),
            example=ProcessDefinition.model_validate(load_example("supplier_onboarding")),
            roles=list(Role),
        )
    )


def start_process_instance(
    tx: Tx,
    principal: Principal,
    process_key: str,
    form: Mapping[str, Any],
    idempotency_key: str | None = None,
) -> Done[StartedView]:
    """With a key that this user has used before, the first request comes back unchanged."""
    if idempotency_key is not None and (
        replay := _replay(tx, principal, idempotency_key, process_key, form)
    ):
        return replay
    version = _visible_process(tx, principal, process_key).current
    if version is None:
        raise _nothing_published(process_key)
    # Being published is the proof that the definition is valid.
    defn = ValidatedDefinition(version.definition)
    directory = load_directory(tx)
    parsed = parse_form(version.definition.form_fields, form)
    state, events = engine.start(defn, directory, next_instance_id(tx), principal.user_id, parsed)
    insert_instance(tx, version.id, state)
    insert_notifications(tx, state.id, _notifications(events))
    if idempotency_key is not None:
        used = UsedKey(process_key, parsed, state.id)
        insert_key(tx, principal.user_id, idempotency_key, used)
    view = _instance_view(tx, InstanceRecord(version, defn, state), directory)
    started = StartedView(**dict(view), is_replay=False, replay_note=None)
    return Done(started, "instance", state.id, _audit_detail(view, events))


def _replay(
    tx: Tx, principal: Principal, key: str, process_key: str, form: Mapping[str, Any]
) -> Done[StartedView] | None:
    """The request that this key created, as it is now. None when the key is new."""
    if is_blank(key) or len(key) > MAX_KEY_LENGTH:
        raise _invalid(
            "idempotency_key",
            f"An idempotency_key needs 1 to {MAX_KEY_LENGTH} characters that are not all blank. "
            "Nothing was changed. Use a new unique text, or leave idempotency_key out.",
        )
    used = find_key(tx, principal.user_id, key)
    if used is None:
        return None
    if used.process_key != process_key or not _same_form(used.form, form):
        difference = (
            "a different form" if used.process_key == process_key else "a different process"
        )
        message = (
            f"The idempotency_key '{key}' was already used to start {used.instance_id} on "
            f"'{used.process_key}', and this call has {difference}. Nothing was changed. If the "
            "user wants another request, call this tool again with a new key. If they want the "
            f"earlier one, call get_instance with {used.instance_id}."
        )
        raise _invalid("idempotency_key", message, instance_id=used.instance_id)
    view = _instance_view(tx, load_instance(tx, used.instance_id), load_directory(tx))
    note = (
        f"This idempotency_key was used before, so no new request was created. This is "
        f"{used.instance_id}, which the first call created, as it is now."
    )
    detail = _audit_detail(view, ()) | {"is_replay": True}
    started = StartedView(**dict(view), is_replay=True, replay_note=note)
    return Done(started, "instance", used.instance_id, detail)


def _same_form(first: Mapping[str, Scalar], raw: Mapping[str, Any]) -> bool:
    """The raw form is not parsed, because the process may have a stricter version by now."""
    again = {name: value for name, value in raw.items() if value is not None}
    return first == again and all(  # True equals 1 in Python
        isinstance(first[name], bool) == isinstance(again[name], bool) for name in first
    )


def simulate_request(
    tx: Tx,
    principal: Principal,
    process_key: str,
    form: Mapping[str, Any],
    version: Literal["draft", "published"] = "published",
) -> Done[SimulationView]:
    """What a real start does, then the rest of the path. Nothing is saved."""
    _check_choice("version", version, ("published", "draft"))
    process = _visible_process(tx, principal, process_key)
    directory = load_directory(tx)
    chosen = (
        process.current
        if version == "published"
        else _draft_to_simulate(process, principal, directory)
    )
    if chosen is None:
        error = _nothing_published(process_key)
        hint = " To try the draft before that, call this tool with version 'draft'."
        raise DomainError(error.code, error.message + hint)
    defn = ValidatedDefinition(chosen.definition)
    parsed = parse_form(chosen.definition.form_fields, form)
    state, events = engine.start(
        defn, directory, InstanceId("simulation"), principal.user_id, parsed
    )
    path = _path(defn, parsed, (*events, *engine.rest_of_path(defn, directory, state)))
    view = SimulationView(
        process_key=process_key,
        process_name=chosen.definition.name,
        version_no=chosen.version_no,
        version_status=chosen.status,
        applicant_id=principal.user_id,
        form=parsed,
        path=path,
        note="This was a dry run. No request exists, and nobody was asked or notified. The path is "
        "the one a request with this form takes when every approver approves.",
    )
    detail = {
        "version_no": chosen.version_no,
        "version_status": chosen.status,
        "path": [node.node_id for node in path],
    }
    return Done(view, "process", process_key, detail)


def _draft_to_simulate(
    process: ProcessRecord, principal: Principal, directory: Directory
) -> VersionRecord:
    if Role.ADMIN not in principal.roles:
        raise DomainError(
            ErrorCode.PERMISSION_DENIED,
            "Only an admin can simulate a draft. Leave version out to simulate the published "
            "version, which is the one that a new request uses.",
            {"required_roles": [Role.ADMIN], "your_roles": sorted(principal.roles)},
        )
    if process.draft is None:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"Process '{process.key}' has no draft. Leave version out to simulate its published "
            "version. To change the process, call create_draft_from_published first.",
        )
    _check_draft(process.draft, directory)
    return process.draft


def _path(
    defn: ValidatedDefinition, form: Mapping[str, Scalar], events: Iterable[Event]
) -> list[PathMark | PathApproval | PathChoice | PathNotification]:
    """The events of one walk, told node by node."""
    [start] = [node.id for node in defn.nodes.values() if isinstance(node, StartEvent)]
    order = {start: None}
    came_from: defaultdict[str, list[str]] = defaultdict(list)
    left_by: dict[str, str] = {}
    people: defaultdict[str, set[str]] = defaultdict(set)
    for event in events:
        match event:
            case FlowTaken(flow_id, source, target):
                order.pop(target, None)  # a join belongs where its last branch arrives
                order[target] = None
                came_from[target].append(source)
                left_by[source] = flow_id
            case TaskCreated(node_id=node_id, candidates=found) | Notified(node_id, found):
                people[node_id] |= found

    path: list[PathMark | PathApproval | PathChoice | PathNotification] = []
    for node_id in order:
        node = defn.nodes[node_id]
        about: dict[str, Any] = {
            "node_id": node_id,
            "name": node.name,
            "comes_after": came_from[node_id],
        }
        match node:
            case UserTask(completion=completion):
                approvers = sorted(people[node_id])
                path.append(PathApproval(**about, approvers=approvers, completion=completion))
            case SendTask():
                path.append(PathNotification(**about, recipients=sorted(people[node_id])))
            case ExclusiveGateway():
                [taken] = [f for f in defn.outgoing[node_id] if f.id == left_by[node_id]]
                reason = _why(node, taken, defn.outgoing[node_id], form)
                path.append(PathChoice(**about, leads_to=taken.target, reason=reason))
            case ParallelGateway():
                is_fork = len(defn.outgoing[node_id]) > 1
                path.append(PathMark(**about, kind="fork" if is_fork else "join"))
            case StartEvent():
                path.append(PathMark(**about, kind="start"))
            case EndEvent():
                path.append(PathMark(**about, kind="end"))
    return path


def _why(
    gateway: ExclusiveGateway,
    taken: SequenceFlow,
    flows: Iterable[SequenceFlow],
    form: Mapping[str, Scalar],
) -> str:
    """Why the engine took this branch: the first condition that holds, or none does."""

    def values(conditions: Sequence[Condition]) -> str:
        return " ".join(
            f"{literal(name)} is {literal(form[name])}."
            if name in form
            else f"{literal(name)} is empty."
            for name in dict.fromkeys(condition.field for condition in conditions)
        )

    if taken.id != gateway.default_flow and taken.condition:
        condition = taken.condition
        return f"The condition {_condition_text(condition)} holds. {values([condition])}"
    failed = [flow.condition for flow in flows if flow.condition]
    if not failed:
        return "This is the only way on from here."
    return (
        f"The default branch, because no condition holds: "
        f"{', '.join(map(_condition_text, failed))}. {values(failed)}"
    )


def list_pending_approvals(tx: Tx, principal: Principal) -> Done[PendingApprovals]:
    directory = load_directory(tx)
    items = []
    for instance_id in instances_awaiting(tx, principal.user_id):
        record = load_instance(tx, instance_id)
        sent = load_reminders(tx, instance_id)
        for task in record.state.tasks:
            if task.status == "pending" and principal.user_id in task.candidates:
                reminded = [reminder.at for reminder in sent if task.id in reminder.task_ids]
                items.append(
                    PendingApproval(
                        task_id=task.id,
                        node_name=record.defn.nodes[task.node_id].name,
                        instance_id=instance_id,
                        process_name=record.version.definition.name,
                        applicant_name=directory.users[record.state.applicant].name,
                        form=dict(record.state.form),
                        transferred_to_you_by=_received_from(task, principal, directory),
                        times_reminded=len(reminded),
                        last_reminded_at=max(reminded, default=None),
                    )
                )
    return Done(PendingApprovals(items=items))


def _received_from(task: Task, principal: Principal, directory: Directory) -> ReceivedFrom | None:
    received = [one for one in task.handovers if one.to_user == principal.user_id]
    if not received:
        return None
    giver = directory.users[received[-1].from_user]
    return ReceivedFrom(user_id=giver.id, name=giver.name, comment=received[-1].comment)


def approve_request(
    tx: Tx, principal: Principal, task_id: str, comment: str | None = None
) -> Done[ApprovalView]:
    command = Approve(TaskId(task_id), principal.user_id, _written(comment))
    record = _instance_with_task(tx, principal, command.task_id)
    instance, events = _applied(tx, record, command)
    view = ApprovalView(
        task_id=task_id,
        node_name=_node_name(instance, task_id),
        comment=command.comment,
        notified=sorted({user for event in _notifications(events) for user in event.recipients}),
        form_fields_left_empty=_left_empty(record),
        instance=instance,
    )
    detail = {"task_id": task_id, "comment": command.comment} | _audit_detail(instance, events)
    return Done(view, "instance", instance.instance_id, detail)


def reject_request(tx: Tx, principal: Principal, task_id: str, comment: str) -> Done[RejectionView]:
    command = Reject(TaskId(task_id), principal.user_id, comment.strip())
    record = _instance_with_task(tx, principal, command.task_id)
    instance, events = _applied(tx, record, command)
    view = RejectionView(
        task_id=task_id,
        node_name=_node_name(instance, task_id),
        comment=command.comment,
        form_fields_left_empty=_left_empty(record),
        instance=instance,
    )
    detail = {"task_id": task_id, "comment": command.comment} | _audit_detail(instance, events)
    return Done(view, "instance", instance.instance_id, detail)


def transfer_task(
    tx: Tx, principal: Principal, task_id: str, to_user_id: str, comment: str | None = None
) -> Done[TaskTransferView]:
    receiver = UserId(to_user_id)
    command = Transfer(TaskId(task_id), principal.user_id, receiver, _written(comment))
    record = _instance_with_task(tx, principal, command.task_id)
    instance, events = _applied(tx, record, command)
    view = TaskTransferView(
        task_id=task_id,
        node_name=_node_name(instance, task_id),
        from_user_id=command.actor,
        to_user_id=command.receiver,
        comment=command.comment,
        instance=instance,
    )
    detail = {"task_id": task_id, "comment": command.comment} | _audit_detail(instance, events)
    return Done(view, "instance", instance.instance_id, detail)


def remind_approvers(
    tx: Tx, principal: Principal, instance_id: str, now: Callable[[], datetime]
) -> Done[ReminderSentView]:
    """One reminder for everyone who holds a pending task of this request."""
    record = _visible_instance(tx, principal, instance_id)
    state = record.state
    _check_reminder(state, principal)
    pending = [task for task in state.tasks if task.status == "pending"]
    sent = insert_reminder(tx, state.id, now(), pending)
    view = ReminderSentView(
        instance_id=state.id,
        reminded_at=sent.at,
        recipients=sorted(sent.recipients),
        note="They see the reminder when they next call list_pending_approvals. No message leaves "
        "this server.",
    )
    detail = {
        "process_key": record.version.process_key,
        "version_no": record.version.version_no,
        "recipients": view.recipients,
    }
    return Done(view, "instance", state.id, detail)


def _check_reminder(state: engine.InstanceState, principal: Principal) -> None:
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


def get_comment_context(tx: Tx, principal: Principal, task_id: str) -> Done[CommentContextView]:
    """What an agent needs to draft a comment. Nothing here writes one."""
    record = _instance_with_task(tx, principal, TaskId(task_id))
    state = record.state
    task = open_task(state, TaskId(task_id), principal.user_id, "comment on")
    [step] = [step for step in _open_steps(record) if step.node_id == task.node_id]
    decisions = recent_decisions(
        tx,
        _viewer(principal),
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
    return Done(view, "instance", state.id, {"task_id": task.id})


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


def resubmit_request(
    tx: Tx, principal: Principal, instance_id: str, form: Mapping[str, Any]
) -> Done[InstanceView]:
    """The form is checked against the version that the request runs on."""
    record = _visible_instance(tx, principal, instance_id)
    # First, so that nobody is told to correct a form that could not be sent anyway.
    engine.check_resubmission(record.state, principal.user_id)
    parsed = parse_form(record.version.definition.form_fields, form)
    instance, events = _applied(tx, record, Resubmit(principal.user_id, parsed))
    before = record.state.form
    changes = {
        name: {"before": before.get(name), "after": parsed.get(name)}
        for name in dict.fromkeys([*before, *parsed])
        if before.get(name) != parsed.get(name)
    }
    detail = {"changes": changes} | _audit_detail(instance, events)
    return Done(instance, "instance", instance_id, detail)


def get_instance(tx: Tx, principal: Principal, instance_id: str) -> Done[InstanceView]:
    """Visible to the applicant, anyone who has or had a task on it, and admins."""
    record = _visible_instance(tx, principal, instance_id)
    return Done(_instance_view(tx, record, load_directory(tx)), "instance", instance_id)


def search_requests(
    tx: Tx,
    principal: Principal,
    status: InstanceStatus | None = None,
    process_key: str | None = None,
    involvement: Involvement | None = None,
    text: str | None = None,
    limit: int = 20,
) -> Done[FoundRequests]:
    """Only finds what get_instance would show this person."""
    _check_choice("status", status, get_args(InstanceStatus))
    _check_choice("involvement", involvement, get_args(Involvement))
    _check_limit(limit, MAX_FOUND)
    if process_key is not None:
        _visible_process(tx, principal, process_key)
    found = find_instances(
        tx,
        principal.user_id,
        _viewer(principal),
        status=status,
        process_key=process_key,
        involvement=involvement,
    )
    wanted = (text or "").strip().casefold()
    matches = [
        instance_id
        for instance_id, form in found
        if any(wanted in str(value).casefold() for value in (instance_id, *form.values()))
    ]
    directory = load_directory(tx)
    view = FoundRequests(
        requests=[_found(load_instance(tx, id_), directory) for id_ in matches[:limit]],
        total_matches=len(matches),
        note=_left_out(len(matches), limit, MAX_FOUND),
    )
    filters = {
        "status": status,
        "process_key": process_key,
        "involvement": involvement,
        "text": text,
    }
    asked = {name: value for name, value in filters.items() if value is not None}
    return Done(view, detail={"filters": asked, "total_matches": len(matches)})


def _found(record: InstanceRecord, directory: Directory) -> FoundRequest:
    state = record.state
    steps = _open_steps(record)
    waits_for = {user_id for step in steps for user_id in step.waiting_for}
    return FoundRequest(
        instance_id=state.id,
        process_key=record.version.process_key,
        process_name=record.version.definition.name,
        applicant_id=state.applicant,
        applicant_name=directory.users[state.applicant].name,
        status=state.status,
        round=state.round,
        waits_at=[step.name for step in steps],
        waits_for=[state.applicant] if state.status == "returned" else sorted(waits_for),
    )


def get_audit_log(
    tx: Tx,
    principal: Principal,
    instance_id: str | None = None,
    actor: str | None = None,
    tool: str | None = None,
    outcome: Outcome | None = None,
    limit: int = 50,
) -> Done[AuditRows]:
    """The rows of one request for whoever may see it, or of everything for an admin."""
    if instance_id is not None:
        _visible_instance(tx, principal, instance_id)
    elif Role.ADMIN not in principal.roles:
        raise DomainError(
            ErrorCode.PERMISSION_DENIED,
            "Only an admin can read the audit log of everything. Pass the instance_id of one "
            "request to read its rows. search_requests finds the requests you can see.",
            {"required_roles": [Role.ADMIN], "your_roles": sorted(principal.roles)},
        )
    _check_choice("actor", actor, load_directory(tx).users)
    _check_choice("tool", tool, POLICY)
    _check_choice("outcome", outcome, get_args(Outcome))
    _check_limit(limit, MAX_AUDIT_ROWS)
    entries, total = search_audit(
        tx,
        limit,
        instance_id=InstanceId(instance_id) if instance_id is not None else None,
        actor=actor,
        tool=tool,
        outcome=outcome,
    )
    view = AuditRows(
        rows=[AuditRow(**asdict(entry)) for entry in entries],
        total_matches=total,
        note=_left_out(total, limit, MAX_AUDIT_ROWS),
    )
    filters = {"actor": actor, "tool": tool, "outcome": outcome}
    asked = {name: value for name, value in filters.items() if value is not None}
    target_type: Literal["instance"] | None = "instance" if instance_id is not None else None
    return Done(view, target_type, instance_id, {"filters": asked})


def _left_out(total: int, limit: int, most: int) -> str | None:
    if total <= limit:
        return None
    more = f", or raise limit, which can be up to {most}" if limit < most else ""
    return (
        f"Only the newest {limit} of {total} matches are shown. To see the others, narrow the "
        f"filters{more}."
    )


def _check_choice(argument: str, value: str | None, allowed: Iterable[str]) -> None:
    """Checked here and not by the SDK, whose refusal has neither an envelope nor an audit row."""
    if value is not None and value not in allowed:
        raise _invalid(
            argument, f"{argument} cannot be '{value}'. Use one of these: {', '.join(allowed)}."
        )


def _check_limit(limit: int, most: int) -> None:
    if not 1 <= limit <= most:
        raise _invalid("limit", f"limit has to be from 1 to {most}, and {limit} is not.")


def _invalid(argument: str, message: str, **details: str) -> DomainError:
    issues = [{"path": argument, "message": message}]
    return DomainError(ErrorCode.INVALID_INPUT, message, {"issues": issues} | details)


def _applied(
    tx: Tx, record: InstanceRecord, command: Command
) -> tuple[InstanceView, tuple[Event, ...]]:
    directory = load_directory(tx)
    state, events = engine.apply(record.defn, directory, record.state, command)
    save_instance(tx, state)
    insert_notifications(tx, state.id, _notifications(events))
    return _instance_view(tx, replace(record, state=state), directory), events


def _node_name(instance: InstanceView, task_id: str) -> str:
    return next(task.node_name for task in instance.tasks if task.task_id == task_id)


def _left_empty(record: InstanceRecord) -> list[str]:
    fields = record.version.definition.form_fields
    return [field.name for field in fields if field.name not in record.state.form]


def _audit_detail(instance: InstanceView, events: Iterable[Event]) -> dict[str, Any]:
    return {
        "process_key": instance.process_key,
        "version_no": instance.version_no,
        "events": _json_events(events),
    }


def _visible_instance(tx: Tx, principal: Principal, instance_id: str) -> InstanceRecord:
    """NOT_FOUND for anyone who may not see it, so ids cannot be probed."""
    if not is_visible(tx, InstanceId(instance_id), _viewer(principal)):
        raise no_instance(instance_id)
    return load_instance(tx, InstanceId(instance_id))


def _instance_with_task(tx: Tx, principal: Principal, task_id: TaskId) -> InstanceRecord:
    """Like _visible_instance. The numbers of tasks can be guessed as easily."""
    instance_id = instance_of_task(tx, task_id)
    if not is_visible(tx, instance_id, _viewer(principal)):
        raise no_task(task_id)
    return load_instance(tx, instance_id)


def _written(comment: str | None) -> str | None:
    """None for a comment in which nobody would see anything."""
    return None if comment is None or is_blank(comment) else comment.strip()


def _viewer(principal: Principal) -> UserId | None:
    """Whose requests to look at. None for an admin, who sees every request."""
    return None if Role.ADMIN in principal.roles else principal.user_id


def _visible_process(tx: Tx, principal: Principal, key: str) -> ProcessRecord:
    """NOT_FOUND lists what the caller can see. For anyone but an admin, a process that has only a
    draft is not in that list, so it cannot be told from one that does not exist."""
    known = process_names(tx, unpublished=Role.ADMIN in principal.roles)
    if key not in known:
        hint = f"The known keys are: {', '.join(known)}." if known else "None is published yet."
        raise DomainError(
            ErrorCode.NOT_FOUND,
            f"No process with key '{key}'. {hint}",
            {"known_processes": [{"key": k, "name": name} for k, name in known.items()]},
        )
    return load_process(tx, key)


def _nothing_published(key: str) -> DomainError:
    return DomainError(
        ErrorCode.INVALID_STATE,
        f"Process '{key}' has no published version. Publish its draft with publish_process first.",
    )


def _report(definition: ProcessDefinition, directory: Directory) -> ValidationReport:
    result = validate(definition, directory)
    issues = result if isinstance(result, list) else []
    return ValidationReport(valid=not issues, issues=issues)


def _check_draft(draft: VersionRecord, directory: Directory) -> None:
    report = _report(draft.definition, directory)
    if not report.valid:
        raise DomainError(
            ErrorCode.VALIDATION_FAILED,
            f"The draft of '{draft.process_key}' has {len(report.issues)} issue(s) to fix first.",
            {"issues": [issue.model_dump(mode="json") for issue in report.issues]},
        )


def _saved_draft(tx: Tx, draft: VersionRecord) -> Done[DraftView]:
    view = DraftView(
        process_key=draft.process_key,
        name=draft.definition.name,
        version_no=draft.version_no,
        validation=_report(draft.definition, load_directory(tx)),
    )
    detail = {
        "version_no": draft.version_no,
        "definition_sha256": _sha256(draft.definition),
        "valid": view.validation.valid,
    }
    return Done(view, "process", draft.process_key, detail)


def _sha256(definition: ProcessDefinition) -> str:
    canonical = json.dumps(
        definition.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _version_view(version: VersionRecord) -> VersionView:
    return VersionView(
        version_no=version.version_no,
        status=version.status,
        outline=_outline(version.definition),
        definition=version.definition,
    )


def _description(definition: ProcessDefinition) -> list[str]:
    name = f"process {literal(definition.name)}"
    return [name, *_form_lines(definition), *_outline(definition)]


def _form_lines(definition: ProcessDefinition) -> list[str]:
    return [_field_line(field) for field in definition.form_fields]


def _field_line(field: FormField) -> str:
    line = f"field {literal(field.name)}: {field.type}"
    line += ", required" if field.required else ", optional"
    if field.min is not None:
        line += f", at least {literal(field.min)}"
    if field.options:
        line += f", one of {', '.join(map(literal, field.options))}"
    return line


def _outline(definition: ProcessDefinition) -> list[str]:
    """Drafts are outlined too, so a flow may name a node that does not exist.

    What an author typed is always in quotes, so no name can pass for another part of a line.
    """
    nodes = {node.id: node for node in definition.nodes}
    name_counts = Counter(node.name for node in definition.nodes)
    incoming = Counter(flow.target for flow in definition.flows)
    outgoing = Counter(flow.source for flow in definition.flows)
    conditions = Counter(flow.source for flow in definition.flows if flow.condition)

    def is_fork(node: Node | None) -> bool:
        return isinstance(node, ParallelGateway) and outgoing[node.id] > 1

    def is_join(node: Node | None) -> bool:
        return isinstance(node, ParallelGateway) and incoming[node.id] > 1

    def label(node_id: str) -> str:
        node = nodes.get(node_id)
        if node is None:
            return f"missing node {literal(node_id)}"
        kind = NODE_KINDS.get(node.type, "parallel gateway")
        if is_fork(node) != is_join(node):
            kind = "fork" if is_fork(node) else "join"
        line = f"{kind} {literal(node.name)}"
        return line if name_counts[node.name] == 1 else f"{line} (id {literal(node.id)})"

    lines = []
    condition_no: Counter[str] = Counter()
    for flow in definition.flows:
        source, target = nodes.get(flow.source), nodes.get(flow.target)
        line = f"{label(flow.source)} -> {label(flow.target)}"
        match target:
            case UserTask(assignee=rule, completion="all"):
                line += f" (approver: {_who(rule)}, everyone has to approve)"
            case UserTask(assignee=rule):
                line += f" (approver: {_who(rule)})"
            case SendTask(recipients=rule):
                line += f" (notifies: {_who(rule)})"
            case ParallelGateway() if is_join(target):
                line += " (waits for all branches)"
            case ExclusiveGateway() if conditions[target.id] > 1:
                line += " (takes the first condition that holds)"
        if flow.condition:
            condition_no[flow.source] += 1
            only_one = conditions[flow.source] == 1
            prefix = "if" if only_one else f"condition {condition_no[flow.source]}:"
            line += f" [{prefix} {_condition_text(flow.condition)}]"
        if isinstance(source, ExclusiveGateway) and source.default_flow == flow.id:
            line += " [default]"
        if is_fork(source):
            line += " [in parallel]"
        lines.append(line)
    return lines


def _who(rule: RecipientRule) -> str:
    match rule:
        case Applicant():
            return "applicant"
        case ApplicantManager():
            return "applicant's manager"
        case RoleRule(role=role):
            return f"role {literal(role)}"
        case UserRule(user_id=user_id):
            return f"user {literal(user_id)}"


def _condition_text(condition: Condition) -> str:
    sign = OPERATOR_SIGNS[condition.op]
    return f"{literal(condition.field)} {sign} {literal(condition.value)}"


def literal(value: Scalar | list[Scalar]) -> str:
    """The value as JSON on one line, with every character that a reader cannot see escaped.

    JSON keeps the text "5000" apart from the number 5000, and a line break from a typed \\n.
    """
    return "".join(
        c if is_readable(c) else json.dumps(c)[1:-1] for c in json.dumps(value, ensure_ascii=False)
    )


def _instance_view(tx: Tx, record: InstanceRecord, directory: Directory) -> InstanceView:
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
        current_nodes=_open_steps(record),
        tasks=[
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
                transfers=transfer_views(handovers_of(state, task).own),
                inherited_transfers=transfer_views(handovers_of(state, task).inherited),
            )
            for task in state.tasks
        ],
        notifications=[
            NotificationView(
                node_id=sent.node_id,
                node_name=nodes[sent.node_id].name,
                recipients=sorted(sent.recipients),
            )
            for sent in load_notifications(tx, state.id)
        ],
        reminders=reminders_of(tx, state.id),
    )


def transfer_views(handovers: Iterable[Handover]) -> list[TransferView]:
    return [
        TransferView(
            from_user_id=handover.from_user,
            to_user_id=handover.to_user,
            comment=handover.comment,
        )
        for handover in handovers
    ]


def reminders_of(tx: Tx, instance_id: InstanceId) -> list[ReminderView]:
    return [
        ReminderView(reminded_at=sent.at, recipients=sorted(sent.recipients))
        for sent in load_reminders(tx, instance_id)
    ]


def _open_steps(record: InstanceRecord) -> list[OpenStep]:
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


def _notifications(events: Iterable[Event]) -> list[Notified]:
    return [event for event in events if isinstance(event, Notified)]


def _json_events(events: Iterable[Event]) -> list[dict[str, Any]]:
    return [
        {"type": type(event).__name__}
        | {k: sorted(v) if isinstance(v, frozenset) else v for k, v in asdict(event).items()}
        for event in events
    ]
