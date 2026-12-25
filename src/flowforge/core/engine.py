"""How a request moves: pure functions from one state to the next, and what happened."""

from collections import defaultdict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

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
from flowforge.core.state import (
    Approve,
    Command,
    Event,
    FlowTaken,
    Handover,
    Handovers,
    InstanceCompleted,
    InstanceId,
    InstanceRerouted,
    InstanceResubmitted,
    InstanceReturned,
    InstanceState,
    MoveEvent,
    Notified,
    Reject,
    Resubmit,
    Task,
    TaskApproved,
    TaskCancelled,
    TaskCreated,
    TaskId,
    TaskRejected,
    TaskTransferred,
    Token,
    TokenId,
    TokensJoined,
    Transfer,
)
from flowforge.core.text import is_blank

Step = tuple[InstanceState, tuple[Event, ...]]


@dataclass(frozen=True)
class Advance:
    tokens: tuple[Token, ...]
    events: tuple[MoveEvent, ...]
    next_seq: int


def advance(
    defn: ValidatedDefinition,
    tokens: tuple[Token, ...],
    decide: Callable[[ExclusiveGateway, Token], SequenceFlow],
    next_seq: int,
    released: frozenset[TokenId] = frozenset(),
) -> Advance:
    """Push every token until it rests on a user task or an incomplete join, or is consumed.

    `released` names tokens whose user task is finished, so they leave it first. The function
    knows nothing about forms or people: the caller picks each token's exclusive branches through
    `decide`.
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
                send(token, decide(node, token))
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
    state = InstanceState(
        id=instance_id,
        applicant=applicant,
        form=form,
        status="running",
        round=1,
        next_seq=1,
        tokens=(),
        tasks=(),
    )
    first = _from_the_start(defn, directory, state)
    rest_of_path(defn, directory, first[0])
    return first


def _from_the_start(defn: ValidatedDefinition, directory: Directory, state: InstanceState) -> Step:
    """One new token in place of any others. Its id is new too, so no earlier task belongs to it."""
    start_event = next(node for node in defn.nodes.values() if isinstance(node, StartEvent))
    token = Token(TokenId(f"K{state.next_seq}"), start_event.id, None)
    return _proceed(defn, directory, replace(state, tokens=(token,), next_seq=state.next_seq + 1))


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
            after, events = _resubmit(defn, directory, state, command)
            rest_of_path(defn, directory, after)
            return after, events
        case Transfer():
            return _transfer(directory, state, command)


def _approve(
    defn: ValidatedDefinition, directory: Directory, state: InstanceState, command: Approve
) -> Step:
    task = _open_task(state, command.task_id, command.actor, "approve")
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
    rejected = _open_task(state, command.task_id, command.actor, "reject")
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


def _resubmit(
    defn: ValidatedDefinition, directory: Directory, state: InstanceState, command: Resubmit
) -> Step:
    check_resubmission(state, command.actor)
    round_ = state.round + 1
    resubmitted = InstanceResubmitted(round_, state.form, command.form)
    after = replace(state, form=command.form, status="running", round=round_)
    changed = frozenset(
        name
        for name in defn.definition.routing_fields
        if state.form.get(name) != command.form.get(name)
    )
    if changed and defn.definition.resubmission == "reroute":
        after = replace(after, path_from_round=round_)
        after, events = _from_the_start(defn, directory, after)
        return after, (resubmitted, InstanceRerouted(changed), *events)
    after, created = _asked_again(state, after)
    return after, (resubmitted, *created)


def _asked_again(returned: InstanceState, after: InstanceState) -> Step:
    """Ask again whoever had not approved. Gateways already passed are not decided again."""
    created = [
        Task(
            TaskId(f"{after.id}-T{number}"),
            task.token_id,
            task.node_id,
            after.round,
            task.candidates,
            "pending",
            handovers=task.handovers,
        )
        for number, task in enumerate(_stopped(returned, returned.round), after.next_seq)
    ]
    return replace(
        after, next_seq=after.next_seq + len(created), tasks=(*after.tasks, *created)
    ), tuple(TaskCreated(task.id, task.node_id, task.candidates) for task in created)


def _transfer(directory: Directory, state: InstanceState, command: Transfer) -> Step:
    """The receiver takes the place of the person who transfers. No token moves."""
    task = _open_task(state, command.task_id, command.actor, "transfer")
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
    # Everyone else who has approved this step or still can. A second task would count them twice.
    taken = [t.candidates for t in standing_tasks(state, task.node_id) if t.id != task.id]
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


def standing_tasks(state: InstanceState, node_id: str) -> list[Task]:
    """The tasks that say how this step stands now.

    A rejected or cancelled task counts only until the request is resubmitted, because then a new
    task takes its place. No task counts any more once the request has begun again at the start.
    """
    stopped = _stopped(state, state.round)
    return [
        task
        for task in state.tasks
        if task.node_id == node_id
        and task.round >= state.path_from_round
        and (task.status in ("pending", "approved") or task in stopped)
    ]


def handovers_of(state: InstanceState, task: Task) -> Handovers:
    """Which transfers happened on this task itself, and which it took over when it was created.

    A resubmission opens its round with one new task for each stopped one, in the same order and
    for the same token. So the place of a task in its round names the task that it replaces, if
    there is one. A request that began again at the start has a new token, so no task is replaced.
    """
    place = [t.id for t in state.tasks if t.round == task.round].index(task.id)
    replaced = _stopped(state, task.round - 1)[place : place + 1]
    count = sum(len(t.handovers) for t in replaced if t.token_id == task.token_id)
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


def task_to_comment_on(state: InstanceState, task_id: TaskId, actor: UserId) -> Task:
    """The task, if this person can decide on it now, and so may ask for help with a comment."""
    return _open_task(state, task_id, actor, "comment on")


def _open_task(state: InstanceState, task_id: TaskId, actor: UserId, action: str) -> Task:
    """The task, if this person can act on it now. `action` is the verb for the error."""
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

    def decide(gateway: ExclusiveGateway, _: Token) -> SequenceFlow:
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
