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
from flowforge.core.form import holds, listed
from flowforge.core.text import is_blank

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
class Handover:
    """One transfer of a task. The comment is a note to the person who received it."""

    from_user: UserId
    to_user: UserId
    comment: str | None = None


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
    # Oldest first, with those of the task it replaces. handovers_of() tells them apart.
    handovers: tuple[Handover, ...] = ()


@dataclass(frozen=True)
class Handovers:
    inherited: tuple[Handover, ...]  # made before the task existed, on the tasks it replaces
    own: tuple[Handover, ...]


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


@dataclass(frozen=True)
class Reject:
    task_id: TaskId
    actor: UserId
    comment: str  # never blank, because it tells the applicant what to fix


@dataclass(frozen=True)
class Resubmit:
    actor: UserId
    form: Mapping[str, Scalar]


@dataclass(frozen=True)
class Transfer:
    task_id: TaskId
    actor: UserId
    receiver: UserId
    comment: str | None = None


Command = Approve | Reject | Resubmit | Transfer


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
class TaskRejected:
    task_id: TaskId
    node_id: str
    actor: UserId


@dataclass(frozen=True)
class TaskCancelled:
    task_id: TaskId
    node_id: str
    cancelled_by: TaskId


@dataclass(frozen=True)
class TaskTransferred:
    task_id: TaskId
    node_id: str
    actor: UserId
    receiver: UserId


@dataclass(frozen=True)
class Notified:
    node_id: str
    recipients: frozenset[UserId]


@dataclass(frozen=True)
class InstanceReturned:
    pass


@dataclass(frozen=True)
class InstanceResubmitted:
    round: int
    before: Mapping[str, Scalar]
    after: Mapping[str, Scalar]


@dataclass(frozen=True)
class InstanceCompleted:
    pass


MoveEvent = FlowTaken | TokensJoined
Event = (
    MoveEvent
    | TaskCreated
    | TaskApproved
    | TaskRejected
    | TaskCancelled
    | TaskTransferred
    | Notified
    | InstanceReturned
    | InstanceResubmitted
    | InstanceCompleted
)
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
    rest_of_path(defn, directory, first[0])
    return first


def rest_of_path(
    defn: ValidatedDefinition, directory: Directory, ahead: InstanceState
) -> tuple[Event, ...]:
    """What happens from here to the end when every approver approves.

    The form fixes the path, so this approves every task in turn. Raises NO_ASSIGNEE when the
    request will reach a step that nobody can approve.
    """
    events: list[Event] = []
    while at_tasks := frozenset(
        token.id for token in ahead.tokens if isinstance(defn.nodes[token.node_id], UserTask)
    ):
        ahead, more = _proceed(defn, directory, ahead, at_tasks)
        events += more
    return tuple(events)


def apply(
    defn: ValidatedDefinition, directory: Directory, state: InstanceState, command: Command
) -> Step:
    match command:
        case Approve():
            return _approve(defn, directory, state, command)
        case Reject():
            return _reject(state, command)
        case Resubmit():
            after, events = _resubmit(state, command)
            rest_of_path(defn, directory, after)
            return after, events
        case Transfer():
            return _transfer(directory, state, command)


def _approve(
    defn: ValidatedDefinition, directory: Directory, state: InstanceState, command: Approve
) -> Step:
    task = open_task(state, command.task_id, command.actor, "approve")
    approved = replace(task, status="approved", acted_by=command.actor, comment=command.comment)
    tasks = tuple(approved if t.id == task.id else t for t in state.tasks)
    # Resubmitting replaces every rejected and cancelled task with a pending one. So in a running
    # instance, a token without pending tasks has all the approvals it needs.
    waiting = any(t.status == "pending" for t in tasks if t.token_id == task.token_id)
    released = frozenset[TokenId]() if waiting else frozenset({task.token_id})

    after, events = _proceed(defn, directory, replace(state, tasks=tasks), released)
    return after, (TaskApproved(task.id, task.node_id, command.actor), *events)


def _reject(state: InstanceState, command: Reject) -> Step:
    """The tokens stay where they are, so that the tasks can come back in the next round."""
    rejected = open_task(state, command.task_id, command.actor, "reject")
    if is_blank(command.comment):
        message = (
            "A rejection needs a comment that tells the applicant what to fix. Nothing was "
            "changed. Ask the user for the reason, then call this tool again with it."
        )
        raise DomainError(
            ErrorCode.INVALID_INPUT, message, {"issues": [{"path": "comment", "message": message}]}
        )

    tasks: list[Task] = []
    cancelled: list[TaskCancelled] = []
    for task in state.tasks:
        if task.id == rejected.id:
            task = replace(task, status="rejected", acted_by=command.actor, comment=command.comment)
        elif task.status == "pending":
            task = replace(task, status="cancelled", cancelled_by=rejected.id)
            cancelled.append(TaskCancelled(task.id, task.node_id, rejected.id))
        tasks.append(task)
    return replace(state, status="returned", tasks=tuple(tasks)), (
        TaskRejected(rejected.id, rejected.node_id, command.actor),
        *cancelled,
        InstanceReturned(),
    )


def _resubmit(state: InstanceState, command: Resubmit) -> Step:
    """Ask again whoever had not approved. Gateways already passed are not decided again."""
    check_resubmission(state, command.actor)
    round_ = state.round + 1
    created = [
        Task(
            TaskId(f"{state.id}-T{number}"),
            task.token_id,
            task.node_id,
            round_,
            task.candidates,
            "pending",
            handovers=task.handovers,
        )
        for number, task in enumerate(_stopped(state, state.round), state.next_seq)
    ]
    after = replace(
        state,
        form=command.form,
        status="running",
        round=round_,
        next_seq=state.next_seq + len(created),
        tasks=(*state.tasks, *created),
    )
    return after, (
        InstanceResubmitted(round_, state.form, command.form),
        *(TaskCreated(task.id, task.node_id, task.candidates) for task in created),
    )


def _transfer(directory: Directory, state: InstanceState, command: Transfer) -> Step:
    """The receiver takes the place of the person who transfers. No token moves."""
    task = open_task(state, command.task_id, command.actor, "transfer")
    _check_receiver(directory, state, task, command.receiver)
    transferred = replace(
        task,
        candidates=task.candidates - {command.actor} | {command.receiver},
        handovers=(*task.handovers, Handover(command.actor, command.receiver, command.comment)),
    )
    tasks = tuple(transferred if t.id == task.id else t for t in state.tasks)
    return replace(state, tasks=tasks), (
        TaskTransferred(task.id, task.node_id, command.actor, command.receiver),
    )


def _check_receiver(
    directory: Directory, state: InstanceState, task: Task, receiver: UserId
) -> None:
    """Raises unless this person can take the task. The error lists everyone who can."""
    at_this_step = [t for t in state.tasks if t.node_id == task.node_id and t.id != task.id]
    # Everyone else who has approved this step or still can. A second task would count them twice.
    taken = [t.candidates for t in at_this_step if t.status in ("pending", "approved")]
    holders = frozenset[UserId]().union(*taken)
    able = directory.users.keys() - task.candidates - holders - {state.applicant}
    if receiver in able:
        return

    people = [directory.users[user_id] for user_id in sorted(able)]
    can_receive = [{"user_id": user.id, "name": user.name} for user in people]
    choice = (
        "Nothing was changed. Ask the user who should take the task instead. These people can: "
        f"{listed(f'{user.id} ({user.name})' for user in people)}."
        if people
        else "Nothing was changed, and nobody else can take this task."
    )
    if receiver not in directory.users:
        raise DomainError(
            ErrorCode.NOT_FOUND,
            f"There is no user with the id '{receiver}'. {choice}",
            {"to_user_id": receiver, "can_receive": can_receive},
        )
    if receiver == state.applicant:
        reason = "is the applicant, and nobody can decide on their own request"
    elif receiver in task.candidates:
        reason = "is already an assignee of this task"
    else:
        reason = (
            "already has a task at the same step of this request, and nobody can approve one step "
            "twice"
        )
    message = f"{directory.users[receiver].name} {reason}. {choice}"
    raise DomainError(
        ErrorCode.INVALID_INPUT,
        message,
        {"issues": [{"path": "to_user_id", "message": message}], "can_receive": can_receive},
    )


def rejected_task(state: InstanceState) -> Task:
    """The task whose rejection returned this instance. It exists only while that is its status."""
    return next(t for t in state.tasks if t.status == "rejected" and t.round == state.round)


def _stopped(state: InstanceState, round_: int) -> list[Task]:
    """The tasks that the rejection in this round ended: the rejected one and the cancelled ones."""
    rejected = {t.id for t in state.tasks if t.round == round_ and t.status == "rejected"}
    return [t for t in state.tasks if t.id in rejected or t.cancelled_by in rejected]


def handovers_of(state: InstanceState, task: Task) -> Handovers:
    """Which transfers happened on this task itself, and which it took over when it was created.

    A resubmission opens its round with one new task for each stopped one, in the same order. So
    the place of a task in its round names the task that it replaces, if there is one.
    """
    place = [t.id for t in state.tasks if t.round == task.round].index(task.id)
    replaced = _stopped(state, task.round - 1)[place : place + 1]
    count = sum(len(t.handovers) for t in replaced)
    return Handovers(task.handovers[:count], task.handovers[count:])


def check_resubmission(state: InstanceState, actor: UserId) -> None:
    """Raises unless this person can resubmit this instance now, whatever the form says."""
    if actor != state.applicant:
        raise DomainError(
            ErrorCode.PERMISSION_DENIED,
            f"Only the applicant can resubmit {state.id}, and that is not the user you act for. "
            "Nothing was changed. get_instance shows who the applicant is.",
            {"instance_id": state.id, "actor": actor},
        )
    match state.status:
        case "returned":
            return
        case "running":
            reason = (
                "is still running, and its form can only be changed after an approver has "
                "rejected it. get_instance shows who has to act now."
            )
        case "completed":
            reason = (
                "is completed, so it cannot be changed any more. If the user needs something "
                "else, start a new request with start_process_instance."
            )
    raise DomainError(
        ErrorCode.INVALID_STATE,
        f"{state.id} {reason}",
        {"instance_id": state.id, "instance_status": state.status},
    )


def open_task(
    state: InstanceState,
    task_id: TaskId,
    actor: UserId,
    action: Literal["approve", "reject", "transfer", "comment on"],
) -> Task:
    """The task, if this person can act on it now."""
    task = next((task for task in state.tasks if task.id == task_id), None)
    if task is None:
        raise DomainError(ErrorCode.NOT_FOUND, f"There is no task {task_id}.", {"task_id": task_id})
    if actor not in task.candidates:
        raise DomainError(
            ErrorCode.NOT_ASSIGNEE,
            f"Only an assignee can {action} task {task.id}. list_pending_approvals shows the tasks "
            f"you can {action}.",
            {"task_id": task.id, "actor": actor},
        )
    if task.status != "pending" or state.status != "running":
        if task.status != "pending":
            reason = (
                f"Task {task.id} is already {task.status}, so there is nothing left to do on it"
            )
        else:
            reason = f"Nobody can {action} task {task.id} while its instance is {state.status}"
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"{reason}. get_instance shows where {state.id} stands, and list_pending_approvals "
            f"shows the tasks you can {action}.",
            {"task_id": task.id, "task_status": task.status, "instance_status": state.status},
        )
    return task


def _proceed(
    defn: ValidatedDefinition,
    directory: Directory,
    state: InstanceState,
    released: frozenset[TokenId] = frozenset(),
) -> Step:
    """Advance the tokens, then create the tasks of each one that reached a new user task."""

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
                "step, but that changes it for every applicant, and a request that has already "
                "started keeps its version.",
                {"node_id": node.id},
            )
        each_alone = [frozenset({user_id}) for user_id in sorted(candidates)]
        for holders in each_alone if node.completion == "all" else [candidates]:
            task_id = TaskId(f"{state.id}-T{moved.next_seq + len(created)}")
            created.append(Task(task_id, token.id, node.id, state.round, holders, "pending"))
            events.append(TaskCreated(task_id, node.id, holders))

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
