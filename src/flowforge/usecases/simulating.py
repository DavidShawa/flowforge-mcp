"""Show the way a request would take, without starting it."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from flowforge.audit_detail import AuditDetail
from flowforge.core import engine
from flowforge.core.definition import (
    Completion,
    Condition,
    EndEvent,
    ExclusiveGateway,
    ParallelGateway,
    Scalar,
    SendTask,
    SequenceFlow,
    StartEvent,
    UserTask,
    ValidatedDefinition,
    VersionStatus,
)
from flowforge.core.describe import condition_text, literal
from flowforge.core.directory import Principal, Role
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.form import parse_form
from flowforge.core.state import Event, FlowTaken, InstanceId, Notified, TaskCreated
from flowforge.store import ProcessRecord, Tx, VersionRecord, load_directory, published_definition
from flowforge.usecases.done import Done
from flowforge.usecases.guards import check_choice, check_draft, nothing_published, visible_process


class PathNode(BaseModel):
    node_id: str
    name: str
    comes_after: list[str]  # node ids. Branches between a fork and its join run in parallel


class PathMark(PathNode):
    kind: Literal["start", "fork", "join", "end"]


class PathApproval(PathNode):
    kind: Literal["approval"] = "approval"
    approvers: list[str]
    completion: Completion  # whether one of `approvers` is enough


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
    version_status: VersionStatus
    applicant_id: str
    form: dict[str, Scalar]
    path: list[
        Annotated[
            PathMark | PathApproval | PathChoice | PathNotification, Field(discriminator="kind")
        ]
    ]
    note: str


def simulate_request(
    tx: Tx,
    principal: Principal,
    process_key: str,
    form: Mapping[str, Any],
    version: VersionStatus = "published",
) -> Done[SimulationView]:
    """What a real start does, then the rest of the path. Nothing is saved."""
    check_choice("version", version, ("published", "draft"))
    process = visible_process(tx, principal, process_key)
    directory = load_directory(tx)
    if version == "draft":
        chosen = _draft_to_simulate(process, principal)
        defn = check_draft(chosen, directory)
    else:
        chosen = _version_in_use(process)
        defn = published_definition(chosen)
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
    detail = AuditDetail(
        version_no=chosen.version_no,
        version_status=chosen.status,
        path=[node.node_id for node in path],
    )
    return Done(view, "process", process_key, detail)


def _version_in_use(process: ProcessRecord) -> VersionRecord:
    if process.current is None:
        error = nothing_published(process.key)
        hint = " To try the draft before that, call this tool with version 'draft'."
        raise DomainError(error.code, error.message + hint)
    return process.current


def _draft_to_simulate(process: ProcessRecord, principal: Principal) -> VersionRecord:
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
        return f"The condition {condition_text(condition)} holds. {values([condition])}"
    failed = [flow.condition for flow in flows if flow.condition]
    if not failed:
        return "This is the only way on from here."
    return (
        f"The default branch, because no condition holds: "
        f"{', '.join(map(condition_text, failed))}. {values(failed)}"
    )
