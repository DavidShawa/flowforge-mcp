"""Everything the live view shows, read in one transaction. Nothing here writes."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel

from flowforge.core.definition import (
    Condition,
    FormField,
    Node,
    ProcessDefinition,
    RecipientRule,
    Scalar,
    SendTask,
    UserTask,
)
from flowforge.core.directory import Directory
from flowforge.core.engine import InstanceId, handovers_of, rejected_task
from flowforge.core.validation import Issue, validate
from flowforge.store import (
    TASK_ID,
    AuditEntry,
    Tx,
    VersionRecord,
    load_directory,
    load_instance,
    load_process,
    newest_audit,
    newest_instances,
    process_names,
    successes_on_instances,
    versions_of,
)
from flowforge.usecases import (
    OPERATOR_SIGNS,
    ReminderView,
    TransferView,
    literal,
    reminders_of,
    transfer_views,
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


class Person(BaseModel):
    name: str
    department_id: str


class DiagramNode(BaseModel):
    id: str
    type: str
    name: str
    assignee: RecipientRule | None  # who approves, or who is notified
    completion: Literal["any", "all"] | None  # only for a step that is approved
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
    status: Literal["draft", "published"]
    nodes: list[DiagramNode]
    flows: list[DiagramFlow]
    form: list[FormField]
    issues: list[Issue]


class ProcessBoard(BaseModel):
    key: str
    name: str
    current_version: int | None
    versions: list[VersionBoard]


class TaskBoard(BaseModel):
    id: str
    node_id: str
    round: int
    status: Literal["pending", "approved", "rejected", "cancelled"]
    candidates: list[str]
    acted_by: str | None
    comment: str | None
    cancelled_by: str | None  # the task whose rejection cancelled this one
    transfers: list[TransferView]  # of this task itself, oldest first
    inherited_transfers: list[TransferView]  # of the tasks it replaces, from earlier rounds


class RequestBoard(BaseModel):
    id: str
    process_key: str
    version_no: int
    applicant_id: str
    status: Literal["running", "returned", "completed"]
    round: int
    returned_by: str | None  # the task that was rejected, while the request is returned
    form: dict[str, Scalar]
    at: list[str]  # the node of every token
    tasks: list[TaskBoard]
    taken: list[str]  # ids of the flows it went through
    notified: dict[str, list[str]]  # user ids by node
    reminders: list[ReminderView]  # sent by the applicant, oldest first


class Change(BaseModel):
    before: Scalar | None  # None when the field was empty
    after: Scalar | None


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
    route: list[str]  # ids of the flows that this call moved the request through
    to: list[str]  # who received the task, or who was reminded
    is_replay: bool  # a repeated start, which created nothing


class Board(BaseModel):
    departments: dict[str, str]
    people: dict[str, Person]
    processes: list[ProcessBoard]
    requests: list[RequestBoard]  # newest first
    older_requests: int
    activity: list[Activity]  # newest first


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
        activity=[_activity(id_, entry) for id_, entry in newest_audit(tx, MAX_ACTIVITY)],
    )


def read_processes(tx: Tx, directory: Directory) -> list[ProcessBoard]:
    """In the order of their keys, those that only have a draft included."""
    return [_process(tx, key, directory) for key in process_names(tx, unpublished=True)]


def read_requests(tx: Tx) -> tuple[list[RequestBoard], int]:
    """The newest MAX_REQUESTS, newest first, and how many older ones there are."""
    newest, total = newest_instances(tx, MAX_REQUESTS)
    history: defaultdict[str, list[AuditEntry]] = defaultdict(list)
    for entry in successes_on_instances(tx, newest):
        history[str(entry.target_id)].append(entry)
    requests = [_request(tx, id_, history[id_]) for id_ in newest]
    return requests, total - len(newest)


def read_request(tx: Tx, instance_id: InstanceId) -> RequestBoard:
    """Raises NOT_FOUND."""
    return _request(tx, instance_id, successes_on_instances(tx, [instance_id]))


def _process(tx: Tx, key: str, directory: Directory) -> ProcessBoard:
    process = load_process(tx, key)
    return ProcessBoard(
        key=key,
        name=process.name,
        current_version=process.current.version_no if process.current else None,
        versions=[_version(version, directory) for version in versions_of(tx, key)],
    )


def _version(version: VersionRecord, directory: Directory) -> VersionBoard:
    drawn = _Drawing(version.definition.model_dump_json(), directory)
    nodes, flows = _draw(drawn)
    # Being published is the proof that a definition is valid.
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
class _Drawing:
    """A cache key. The people are seed data and do not change."""

    definition: str
    directory: Directory = field(compare=False)


@lru_cache(maxsize=256)
def _issues(drawn: _Drawing) -> tuple[Issue, ...]:
    result = validate(ProcessDefinition.model_validate_json(drawn.definition), drawn.directory)
    return tuple(result) if isinstance(result, list) else ()


@lru_cache(maxsize=256)
def _draw(drawn: _Drawing) -> tuple[tuple[DiagramNode, ...], tuple[DiagramFlow, ...]]:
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


def _events(entry: AuditEntry, kind: str) -> list[dict[str, Any]]:
    events = (entry.detail or {}).get("events", [])
    return [event for event in events if event["type"] == kind]


def _route(entry: AuditEntry) -> list[str]:
    return [event["flow_id"] for event in _events(entry, "FlowTaken")]


def _request(tx: Tx, instance_id: InstanceId, history: Sequence[AuditEntry]) -> RequestBoard:
    record = load_instance(tx, instance_id)
    state = record.state
    return RequestBoard(
        id=state.id,
        process_key=record.version.process_key,
        version_no=record.version.version_no,
        applicant_id=state.applicant,
        status=state.status,
        round=state.round,
        returned_by=rejected_task(state).id if state.status == "returned" else None,
        form=dict(state.form),
        at=[token.node_id for token in state.tokens],
        tasks=[
            TaskBoard(
                id=task.id,
                node_id=task.node_id,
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
        taken=[flow for entry in history for flow in _route(entry)],
        notified={
            event["node_id"]: event["recipients"]
            for entry in history
            for event in _events(entry, "Notified")
        },
        reminders=reminders_of(tx, state.id),
    )


def _activity(id_: int, entry: AuditEntry) -> Activity:
    detail = entry.detail or {}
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
        process_key=entry.target_id
        if entry.target_type == "process"
        else detail.get("process_key"),
        version_no=detail.get("version_no"),
        request_id=request_id,
        task_id=detail.get("task_id") or (entry.target_id if entry.target_type == "task" else None),
        comment=detail.get("comment"),
        changes=detail.get("changes"),
        route=_route(entry),
        to=[event["receiver"] for event in _events(entry, "TaskTransferred")]
        or detail.get("recipients", []),
        is_replay=detail.get("is_replay", False),
    )
