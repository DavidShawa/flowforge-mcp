"""Everything the live view shows, read in one transaction. Nothing here writes."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from operator import itemgetter
from typing import Literal

from pydantic import BaseModel, Field

from flowforge.audit_detail import AuditDetail, Change, read_detail
from flowforge.core.definition import (
    Completion,
    Condition,
    FormField,
    Node,
    ProcessDefinition,
    RecipientRule,
    Scalar,
    SendTask,
    UserTask,
    ValidatedDefinition,
    VersionStatus,
)
from flowforge.core.describe import OPERATOR_SIGNS, literal
from flowforge.core.directory import Directory
from flowforge.core.engine import rejected_task
from flowforge.core.state import (
    FlowTaken,
    InstanceId,
    InstanceRerouted,
    InstanceState,
    InstanceStatus,
    Notified,
    TaskTransferred,
)
from flowforge.core.validation import Issue, validate
from flowforge.store import (
    TASK_ID,
    AuditEntry,
    InstanceRecord,
    ReadUpTo,
    Reminder,
    Tx,
    VersionRecord,
    audit_after,
    load_directory,
    load_instances,
    load_notifications,
    load_process,
    load_reminders_of,
    load_version,
    newest_audit,
    newest_audit_except,
    newest_instances,
    process_names,
    successes_on_instances,
    versions_of,
)
from flowforge.views import (
    ReminderView,
    Standing,
    TaskView,
    reminder_views,
    standing_at,
    task_views,
)
from flowforge.web.layout import Place, layout

MAX_REQUESTS = 100
MAX_ACTIVITY = 200
LOOKUPS = (
    "get_definition_schema",
    "get_process",
    "get_instance",
    "list_pending_approvals",
    "search_requests",
    "get_audit_log",
    "get_comment_context",
)
CHANGES_NOTHING = (*LOOKUPS, "simulate_request", "backtest_draft")
LOOK_BACK = 10_000  # calls, in search of MAX_ACTIVITY that are not look-ups


class Person(BaseModel):
    name: str
    department_id: str


class DiagramNode(BaseModel):
    id: str
    type: str
    name: str
    assignee: RecipientRule | None  # who approves, or who is notified
    completion: Completion | None  # only for a step that is approved
    place: Place


class DiagramFlow(BaseModel):
    id: str
    source: str
    target: str
    condition: str | None
    is_default: bool
    via: list[Place]


class VersionBoard(BaseModel):
    version_no: int
    status: VersionStatus
    nodes: list[DiagramNode]
    flows: list[DiagramFlow]
    form: list[FormField]
    issues: list[Issue]


class ProcessBoard(BaseModel):
    key: str
    name: str
    current_version: int | None
    versions: list[VersionBoard]


class TaskBoard(TaskView):
    """Without the name of the step, which the page takes from the version."""

    node_name: str = Field(exclude=True)


StepStatus = Literal[
    "not_reached",
    "pending",
    "rejected",
    "cancelled",
    "approved",
    "joining",  # waits at a join for the other branches
    "passed",  # a step that nobody has to approve
]


class StepBoard(Standing):
    """How one step of the version stands. A step is current while it is held or joining."""

    node_id: str
    status: StepStatus
    held_by: list[str]  # its approvers, or the applicant while the request is returned


class RequestBoard(BaseModel):
    id: str
    process_key: str
    version_no: int
    applicant_id: str
    status: InstanceStatus
    round: int
    path_from_round: int  # when it last began at the start event
    returned_by: str | None  # the task that was rejected, while the request is returned
    form: dict[str, Scalar]
    at: list[str]  # the node of every token
    # Every one of the version. Those with tasks since the request last began at the start event
    # come first, in the order it reached them.
    steps: list[StepBoard]
    tasks: list[TaskBoard]
    taken: list[str]  # ids of the flows it went through since it last began at the start event
    notified: dict[str, list[str]]  # user ids by node
    reminders: list[ReminderView]  # sent by the applicant, oldest first


class Activity(BaseModel):
    id: int
    at: datetime
    actor_id: str
    tool: str
    lookup: bool
    outcome: str
    error_code: str | None
    process_key: str | None
    version_no: int | None
    request_id: str | None
    task_id: str | None
    comment: str | None
    changes: dict[str, Change] | None  # to the form, by field. Only for a resubmission
    started_again: bool  # a resubmission that asks for every approval on a new path
    route: list[str]  # ids of the flows that this call moved the request through
    to: list[str]  # who received the task, or who was reminded
    is_replay: bool  # a repeated start, which created nothing


class Board(BaseModel):
    departments: dict[str, str]
    people: dict[str, Person]
    processes: list[ProcessBoard]
    requests: list[RequestBoard]  # newest first
    older_requests: int
    # Newest first: the newest MAX_ACTIVITY, and the newest MAX_ACTIVITY that are not look-ups.
    activity: list[Activity]


class Delta(BaseModel):
    """What the calls since one of them have changed. The people never change."""

    # When the call with the highest id before them was. Another time means that the database was
    # reset.
    after: datetime
    processes: list[ProcessBoard]  # those that changed, each with only the versions that changed
    requests: list[RequestBoard]  # those that changed and are among the newest, newest first
    older_requests: int
    # Every call since then, newest first. On PostgreSQL one can be older than the call above.
    activity: list[Activity]


def read_board(tx: Tx) -> Board:
    directory = load_directory(tx)
    requests, older_requests = read_requests(tx)
    return Board(
        departments={d.id: d.name for d in directory.departments.values()},
        people={
            u.id: Person(name=u.name, department_id=u.department_id)
            for u in directory.users.values()
        },
        processes=read_processes(tx, directory),
        requests=requests,
        older_requests=older_requests,
        activity=[_activity(id_, entry) for id_, entry in _newest_activity(tx)],
    )


def _newest_activity(tx: Tx) -> list[tuple[int, AuditEntry]]:
    rows = dict(newest_audit(tx, MAX_ACTIVITY))
    rows |= newest_audit_except(tx, LOOKUPS, MAX_ACTIVITY, LOOK_BACK)
    return sorted(rows.items(), reverse=True, key=itemgetter(0))


def read_delta(tx: Tx, after: ReadUpTo) -> Delta | None:
    """None when it would not be shorter than the board, or when the database was reset."""
    rows = audit_after(tx, after, MAX_ACTIVITY + 1)
    if rows is None or len(rows) > MAX_ACTIVITY:
        return None
    activity = [_activity(id_, entry) for id_, entry in reversed(rows)]
    versions: defaultdict[str, set[int]] = defaultdict(set)
    changed = set()
    for call in activity:
        if call.outcome != "ok" or call.is_replay or call.tool in CHANGES_NOTHING:
            continue
        if call.request_id is not None:
            changed.add(call.request_id)
        elif call.process_key is not None and call.version_no is not None:
            versions[call.process_key].add(call.version_no)
    newest, total = newest_instances(tx, MAX_REQUESTS)
    directory = load_directory(tx)
    return Delta(
        after=after.newest.at,
        processes=[
            _process(tx, key, [load_version(tx, key, no) for no in sorted(numbers)], directory)
            for key, numbers in sorted(versions.items())
        ],
        requests=_requests(tx, [id_ for id_ in newest if id_ in changed]),
        older_requests=total - len(newest),
        activity=activity,
    )


def read_processes(tx: Tx, directory: Directory) -> list[ProcessBoard]:
    """In the order of their keys, those that only have a draft included."""
    return [
        _process(tx, key, versions_of(tx, key), directory)
        for key in process_names(tx, unpublished=True)
    ]


def read_requests(tx: Tx) -> tuple[list[RequestBoard], int]:
    """The newest MAX_REQUESTS, newest first, and how many older ones there are."""
    newest, total = newest_instances(tx, MAX_REQUESTS)
    return _requests(tx, newest), total - len(newest)


def read_request(tx: Tx, instance_id: InstanceId) -> RequestBoard:
    """Raises NOT_FOUND."""
    [request] = _requests(tx, [instance_id])
    return request


def _requests(tx: Tx, ids: Sequence[InstanceId]) -> list[RequestBoard]:
    history: defaultdict[str, list[AuditEntry]] = defaultdict(list)
    for entry in successes_on_instances(tx, ids):
        history[str(entry.target_id)].append(entry)
    records = load_instances(tx, ids)
    notified, reminders = load_notifications(tx, ids), load_reminders_of(tx, ids)
    return [
        _request(record, history[id_], notified[id_], reminders[id_])
        for id_, record in zip(ids, records, strict=True)
    ]


def _process(
    tx: Tx, key: str, versions: Sequence[VersionRecord], directory: Directory
) -> ProcessBoard:
    process = load_process(tx, key)
    return ProcessBoard(
        key=key,
        name=process.name,
        current_version=process.current.version_no if process.current else None,
        versions=[_version(version, directory) for version in versions],
    )


def _version(version: VersionRecord, directory: Directory) -> VersionBoard:
    drawn = Drawing(version.definition.model_dump_json(), directory)
    nodes, flows = _draw(drawn)
    issues = _issues(drawn) if version.status == "draft" else ()
    return VersionBoard(
        version_no=version.version_no,
        status=version.status,
        nodes=list(nodes),
        flows=list(flows),
        form=version.definition.form_fields,
        issues=list(issues),
    )


@dataclass(frozen=True)
class Drawing:
    """A cache key. The people are seed data and do not change."""

    definition: str
    directory: Directory = field(compare=False)


@lru_cache(maxsize=256)
def _issues(drawn: Drawing) -> tuple[Issue, ...]:
    result = validate(ProcessDefinition.model_validate_json(drawn.definition), drawn.directory)
    return tuple(result) if isinstance(result, list) else ()


@lru_cache(maxsize=256)
def _draw(drawn: Drawing) -> tuple[tuple[DiagramNode, ...], tuple[DiagramFlow, ...]]:
    """A draft can repeat an id or lead nowhere. Its issues say so, and the rest is drawn."""
    definition = ProcessDefinition.model_validate_json(drawn.definition)
    nodes = {node.id: node for node in reversed(definition.nodes)}
    ids = list(dict.fromkeys(node.id for node in definition.nodes))
    flows = [flow for flow in definition.flows if flow.source in nodes and flow.target in nodes]
    grid = layout(ids, [(flow.source, flow.target) for flow in flows])
    defaults = {getattr(node, "default_flow", None) for node in nodes.values()}

    def assignee(node: Node) -> RecipientRule | None:
        match node:
            case UserTask(assignee=rule) | SendTask(recipients=rule):
                return rule
        return None

    def condition(rule: Condition) -> str:
        return f"{rule.field} {OPERATOR_SIGNS[rule.op]} {literal(rule.value)}"

    return (
        tuple(
            DiagramNode(
                id=id_,
                type=nodes[id_].type,
                name=nodes[id_].name,
                assignee=assignee(nodes[id_]),
                completion=getattr(nodes[id_], "completion", None),
                place=grid.nodes[id_],
            )
            for id_ in ids
        ),
        tuple(
            DiagramFlow(
                id=flow.id,
                source=flow.source,
                target=flow.target,
                condition=condition(flow.condition) if flow.condition else None,
                is_default=flow.id in defaults,
                via=list(grid.via[index]),
            )
            for index, flow in enumerate(flows)
        ),
    )


def _route(detail: AuditDetail) -> list[FlowTaken]:
    return [event for event in detail.events if isinstance(event, FlowTaken)]


def _taken(history: Sequence[AuditEntry]) -> list[FlowTaken]:
    """The flows of the current path. What the request passed before it began again is no part."""
    taken: list[FlowTaken] = []
    for entry in history:
        detail = read_detail(entry.detail)
        if _started_again(detail):
            taken.clear()
        taken += _route(detail)
    return taken


def _started_again(detail: AuditDetail) -> bool:
    return any(isinstance(event, InstanceRerouted) for event in detail.events)


def steps_of(
    state: InstanceState, defn: ValidatedDefinition, taken: Sequence[FlowTaken]
) -> list[StepBoard]:
    passed = {node_id for flow in taken for node_id in (flow.source, flow.target)}
    resting = {token.node_id for token in state.tokens}

    def status(node_id: str, at: Standing) -> StepStatus:
        if at.rejected_by:
            return "rejected"
        if at.waiting_for:
            return "pending"
        if at.cancelled_for:
            return "cancelled"
        if at.approved_by:
            return "approved"
        if node_id in resting:
            return "joining"
        return "passed" if node_id in passed else "not_reached"

    reached = [task.node_id for task in state.tasks if task.round >= state.path_from_round]
    steps = []
    for node_id in dict.fromkeys([*reached, *defn.nodes]):
        at = standing_at(state, node_id)
        stopped = at.rejected_by or at.cancelled_for
        steps.append(
            StepBoard(
                **dict(at),
                node_id=node_id,
                status=status(node_id, at),
                held_by=at.waiting_for or ([state.applicant] if stopped else []),
            )
        )
    return steps


def _request(
    record: InstanceRecord,
    history: Sequence[AuditEntry],
    notified: Sequence[Notified],
    reminders: Sequence[Reminder],
) -> RequestBoard:
    state = record.state
    taken = _taken(history)
    return RequestBoard(
        id=state.id,
        process_key=record.version.process_key,
        version_no=record.version.version_no,
        applicant_id=state.applicant,
        status=state.status,
        round=state.round,
        path_from_round=state.path_from_round,
        returned_by=rejected_task(state).id if state.status == "returned" else None,
        form=dict(state.form),
        at=[token.node_id for token in state.tokens],
        steps=steps_of(state, record.defn, taken),
        tasks=[TaskBoard(**dict(view)) for view in task_views(record)],
        taken=[flow.flow_id for flow in taken],
        notified={sent.node_id: sorted(sent.recipients) for sent in notified},
        reminders=reminder_views(reminders),
    )


def _activity(id_: int, entry: AuditEntry) -> Activity:
    detail = read_detail(entry.detail)
    received: list[str] = [
        event.receiver for event in detail.events if isinstance(event, TaskTransferred)
    ]
    request_id = None
    if entry.target_type == "instance":
        request_id = entry.target_id
    elif entry.target_type == "task" and (task := TASK_ID.fullmatch(entry.target_id or "")):
        request_id = task[1]
    return Activity(
        id=id_,
        at=entry.at,
        actor_id=entry.actor_id,
        tool=entry.tool,
        lookup=entry.tool in LOOKUPS,
        outcome=entry.outcome,
        error_code=entry.error_code,
        process_key=entry.target_id if entry.target_type == "process" else detail.process_key,
        version_no=detail.version_no,
        request_id=request_id,
        task_id=detail.task_id or (entry.target_id if entry.target_type == "task" else None),
        comment=detail.comment,
        changes=detail.changes,
        started_again=_started_again(detail),
        route=[flow.flow_id for flow in _route(detail)],
        to=received or detail.recipients,
        is_replay=detail.is_replay,
    )
