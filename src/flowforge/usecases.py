"""One function per tool. Each runs inside the caller's transaction and never commits."""

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel

from flowforge.core import engine
from flowforge.core.definition import (
    Applicant,
    ApplicantManager,
    Condition,
    ExclusiveGateway,
    FormField,
    Node,
    ParallelGateway,
    ProcessDefinition,
    RecipientRule,
    RoleRule,
    Scalar,
    SendTask,
    UserRule,
    UserTask,
    ValidatedDefinition,
    parse_definition,
)
from flowforge.core.directory import Directory, Principal, Role
from flowforge.core.engine import (
    Approve,
    Command,
    Event,
    InstanceId,
    Notified,
    Reject,
    Resubmit,
    TaskId,
    rejected_task,
)
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.form import parse_form
from flowforge.core.validation import Issue, validate
from flowforge.examples import load_example
from flowforge.store import (
    InstanceRecord,
    ProcessRecord,
    Tx,
    VersionRecord,
    draft_of,
    insert_draft,
    insert_instance,
    insert_notifications,
    insert_process,
    instance_of_task,
    instances_awaiting,
    load_directory,
    load_instance,
    load_notifications,
    load_process,
    next_instance_id,
    no_instance,
    process_names,
    publish_draft,
    replace_draft,
    save_instance,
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
    "userTask. Do not add steps or branches for a rejection. Every approver can reject, which "
    "sends the request back to its applicant to correct and resubmit. Set min on a number field "
    "when smaller values make no sense. An amount of money that has to be above zero takes a min "
    "of 0.01."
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

# Characters that show nothing although str.isprintable() accepts them.
INVISIBLE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
    "\U000e0100-\U000e01ef]"
)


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


class PendingApproval(BaseModel):
    task_id: str
    node_name: str
    instance_id: str
    process_name: str
    applicant_name: str
    form: dict[str, Scalar]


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
    report = _report(draft_of(process).definition, load_directory(tx))
    if not report.valid:
        raise DomainError(
            ErrorCode.VALIDATION_FAILED,
            f"The draft of '{process_key}' has {len(report.issues)} issue(s) to fix first.",
            {"issues": [issue.model_dump(mode="json") for issue in report.issues]},
        )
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
    tx: Tx, principal: Principal, process_key: str, form: Mapping[str, Any]
) -> Done[InstanceView]:
    version = _visible_process(tx, principal, process_key).current
    if version is None:
        raise _nothing_published(process_key)
    # Being published is the proof that the definition is valid.
    defn = ValidatedDefinition(version.definition)
    directory = load_directory(tx)
    state, events = engine.start(
        defn,
        directory,
        next_instance_id(tx),
        principal.user_id,
        parse_form(version.definition.form_fields, form),
    )
    insert_instance(tx, version.id, state)
    insert_notifications(tx, state.id, _notifications(events))
    view = _instance_view(tx, InstanceRecord(version, defn, state), directory)
    return Done(view, "instance", state.id, _audit_detail(view, events))


def list_pending_approvals(tx: Tx, principal: Principal) -> Done[PendingApprovals]:
    directory = load_directory(tx)
    items = []
    for instance_id in instances_awaiting(tx, principal.user_id):
        record = load_instance(tx, instance_id)
        for task in record.state.tasks:
            if task.status == "pending" and principal.user_id in task.candidates:
                items.append(
                    PendingApproval(
                        task_id=task.id,
                        node_name=record.defn.nodes[task.node_id].name,
                        instance_id=instance_id,
                        process_name=record.version.definition.name,
                        applicant_name=directory.users[record.state.applicant].name,
                        form=dict(record.state.form),
                    )
                )
    return Done(PendingApprovals(items=items))


def approve_request(
    tx: Tx, principal: Principal, task_id: str, comment: str | None = None
) -> Done[ApprovalView]:
    command = Approve(TaskId(task_id), principal.user_id, (comment or "").strip() or None)
    record = load_instance(tx, instance_of_task(tx, command.task_id))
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
    record = load_instance(tx, instance_of_task(tx, command.task_id))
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
    record = load_instance(tx, InstanceId(instance_id))
    involved = {record.state.applicant}.union(*(task.candidates for task in record.state.tasks))
    if principal.user_id not in involved and Role.ADMIN not in principal.roles:
        raise no_instance(instance_id)
    return record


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
        c if c.isprintable() and not INVISIBLE.match(c) else json.dumps(c)[1:-1]
        for c in json.dumps(value, ensure_ascii=False)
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
    )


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
