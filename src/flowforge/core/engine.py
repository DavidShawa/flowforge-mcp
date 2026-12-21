from collections import defaultdict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Literal, NewType

from flowforge.core.definition import (
    Applicant,
    ApplicantManager,
    EndEvent,
    ExclusiveGateway,
    ParallelGateway,
    RecipientRule,
    RoleRule,
    Scalar,
    SendTask,
    SequenceFlow,
    StartEvent,
    UserRule,
    UserTask,
    ValidatedDefinition,
)
from flowforge.core.directory import Directory, Role, UserId
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.form import holds

InstanceId = NewType("InstanceId", str)
TokenId = NewType("TokenId", str)
TaskId = NewType("TaskId", str)


@dataclass(frozen=True)
class Token:
    """A token rests only on a user task or on a parallel join, so it needs no status."""

    id: TokenId  # unique within its instance
    node_id: str
    arrived_via: str | None  # flow id, read by joins


@dataclass(frozen=True)
class Task:
    id: TaskId  # unique across instances
    token_id: TokenId
    node_id: str
    round: int
    candidates: frozenset[UserId]
    status: Literal["pending", "approved", "rejected", "cancelled"]
    acted_by: UserId | None = None
    comment: str | None = None
    cancelled_by: TaskId | None = None


@dataclass(frozen=True)
class InstanceState:
    id: InstanceId
    applicant: UserId
    form: Mapping[str, Scalar]
    status: Literal["running", "returned", "completed"]
    round: int
    next_seq: int  # source of token and task ids, which keeps the engine pure
    tokens: tuple[Token, ...]
    tasks: tuple[Task, ...]


@dataclass(frozen=True)
class Approve:
    task_id: TaskId
    actor: UserId
    comment: str | None = None


Command = Approve


@dataclass(frozen=True)
class FlowTaken:
    flow_id: str
    source: str
    target: str


@dataclass(frozen=True)
class TokensJoined:
    node_id: str


@dataclass(frozen=True)
class TaskCreated:
    task_id: TaskId
    node_id: str
    candidates: frozenset[UserId]


@dataclass(frozen=True)
class TaskApproved:
    task_id: TaskId
    node_id: str
    actor: UserId


@dataclass(frozen=True)
class Notified:
    node_id: str
    recipients: frozenset[UserId]


@dataclass(frozen=True)
class InstanceCompleted:
    pass


MoveEvent = FlowTaken | TokensJoined
Event = MoveEvent | TaskCreated | TaskApproved | Notified | InstanceCompleted
Step = tuple[InstanceState, tuple[Event, ...]]


@dataclass(frozen=True)
class Advance:
    tokens: tuple[Token, ...]
    events: tuple[MoveEvent, ...]
    next_seq: int


def advance(
    defn: ValidatedDefinition,
    tokens: tuple[Token, ...],
    decide: Callable[[ExclusiveGateway], SequenceFlow],
    next_seq: int,
    released: frozenset[TokenId] = frozenset(),
) -> Advance:
    """Push every token until it rests on a user task or an incomplete join, or is consumed.

    `released` names tokens whose user task is finished, so they leave it first. The function
    knows nothing about forms or people: the caller picks exclusive branches through `decide`.
    """
    moving: deque[Token] = deque()
    resting: list[Token] = []
    at_joins: defaultdict[str, dict[str | None, Token]] = defaultdict(dict)  # by flow arrived on
    events: list[MoveEvent] = []

    def send(token: Token, flow: SequenceFlow) -> None:
        events.append(FlowTaken(flow.id, flow.source, flow.target))
        moving.append(replace(token, node_id=flow.target, arrived_via=flow.id))

    for token in tokens:
        if token.id in released:
            send(token, defn.outgoing[token.node_id][0])
        else:
            moving.append(token)

    while moving:
        token = moving.popleft()
        node = defn.nodes[token.node_id]
        outgoing = defn.outgoing[node.id]
        match node:
            case UserTask():
                resting.append(token)
            case EndEvent():
                pass
            case ExclusiveGateway():
                send(token, decide(node))
            case ParallelGateway():
                arrived = at_joins[node.id]
                arrived[token.arrived_via] = token
                if len(arrived) < len(defn.incoming[node.id]):
                    resting.append(token)
                    continue
                joined = {t.id for t in at_joins.pop(node.id).values()}
                if len(joined) > 1:
                    events.append(TokensJoined(node.id))
                    resting = [t for t in resting if t.id not in joined]
                    for t in resting:
                        if t.node_id == node.id:
                            at_joins[node.id][t.arrived_via] = t
                for flow in outgoing:
                    send(Token(TokenId(f"K{next_seq}"), node.id, None), flow)
                    next_seq += 1
            case _:
                send(token, outgoing[0])

    return Advance(tuple(resting), tuple(events), next_seq)


def start(
    defn: ValidatedDefinition,
    directory: Directory,
    instance_id: InstanceId,
    applicant: UserId,
    form: Mapping[str, Scalar],
) -> Step:
    start_event = next(node for node in defn.nodes.values() if isinstance(node, StartEvent))
    state = InstanceState(
        id=instance_id,
        applicant=applicant,
        form=form,
        status="running",
        round=1,
        next_seq=2,
        tokens=(Token(TokenId("K1"), start_event.id, None),),
        tasks=(),
    )
    first = _proceed(defn, directory, state)

    # The form fixes the path, so approve every task in turn to find a later step nobody can do.
    ahead, _ = first
    while at_tasks := frozenset(
        token.id for token in ahead.tokens if isinstance(defn.nodes[token.node_id], UserTask)
    ):
        ahead, _ = _proceed(defn, directory, ahead, at_tasks)
    return first


def apply(
    defn: ValidatedDefinition, directory: Directory, state: InstanceState, command: Command
) -> Step:
    task = next((task for task in state.tasks if task.id == command.task_id), None)
    if task is None:
        raise DomainError(
            ErrorCode.NOT_FOUND,
            f"There is no task {command.task_id}.",
            {"task_id": command.task_id},
        )
    if command.actor not in task.candidates:
        raise DomainError(
            ErrorCode.NOT_ASSIGNEE,
            f"Only an assignee can approve task {task.id}. list_pending_approvals shows the tasks "
            "you can approve.",
            {"task_id": task.id, "actor": command.actor},
        )
    if task.status != "pending" or state.status != "running":
        if task.status != "pending":
            reason = (
                f"Task {task.id} is already {task.status}, so there is nothing left to do on it"
            )
        else:
            reason = f"Task {task.id} cannot be approved while its instance is {state.status}"
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"{reason}. get_instance shows where {state.id} stands, and list_pending_approvals "
            "shows the tasks you can approve.",
            {"task_id": task.id, "task_status": task.status, "instance_status": state.status},
        )

    approved = replace(task, status="approved", acted_by=command.actor, comment=command.comment)
    tasks = tuple(approved if t.id == task.id else t for t in state.tasks)
    held = [t for t in tasks if t.token_id == task.token_id and t.round == state.round]
    done = all(t.status == "approved" for t in held)
    released = frozenset({task.token_id}) if done else frozenset[TokenId]()

    after, events = _proceed(defn, directory, replace(state, tasks=tasks), released)
    return after, (TaskApproved(task.id, task.node_id, command.actor), *events)


def _proceed(
    defn: ValidatedDefinition,
    directory: Directory,
    state: InstanceState,
    released: frozenset[TokenId] = frozenset(),
) -> Step:
    """Advance the tokens, then create a task for each one that reached a new user task."""

    def decide(gateway: ExclusiveGateway) -> SequenceFlow:
        flows = {flow.id: flow for flow in defn.outgoing[gateway.id]}
        default = flows.pop(gateway.default_flow)
        matching = (f for f in flows.values() if f.condition and holds(f.condition, state.form))
        return next(matching, default)

    moved = advance(defn, state.tokens, decide, state.next_seq, released)

    events: list[Event] = []
    for event in moved.events:
        events.append(event)
        if isinstance(event, FlowTaken):
            target = defn.nodes[event.target]
            if isinstance(target, SendTask):
                recipients = _people(target.recipients, directory, state.applicant)
                events.append(Notified(target.id, recipients))

    created: list[Task] = []
    for token in moved.tokens:
        node = defn.nodes[token.node_id]
        if token in state.tokens or not isinstance(node, UserTask):
            continue
        candidates = _people(node.assignee, directory, state.applicant) - {state.applicant}
        if not candidates:
            raise DomainError(
                ErrorCode.NO_ASSIGNEE,
                f"Nobody other than the applicant can approve '{node.name}'. Nothing was changed. "
                "Tell the user. An admin can publish a version with another approver for this "
                "step, but that changes it for every applicant.",
                {"node_id": node.id},
            )
        task_id = TaskId(f"{state.id}-T{moved.next_seq + len(created)}")
        created.append(Task(task_id, token.id, node.id, state.round, candidates, "pending"))
        events.append(TaskCreated(task_id, node.id, candidates))

    if not moved.tokens:
        events.append(InstanceCompleted())
    after = replace(
        state,
        status="running" if moved.tokens else "completed",
        next_seq=moved.next_seq + len(created),
        tokens=moved.tokens,
        tasks=(*state.tasks, *created),
    )
    return after, tuple(events)


def _people(rule: RecipientRule, directory: Directory, applicant: UserId) -> frozenset[UserId]:
    match rule:
        case Applicant():
            return frozenset({applicant})
        case ApplicantManager():
            return frozenset({directory.manager_of(applicant)})
        case RoleRule():
            return directory.with_role(Role(rule.role))
        case UserRule():
            return frozenset({UserId(rule.user_id)})
