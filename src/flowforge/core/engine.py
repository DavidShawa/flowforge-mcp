from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Literal, NewType

from flowforge.core.definition import (
    EndEvent,
    ExclusiveGateway,
    ParallelGateway,
    Scalar,
    SequenceFlow,
    UserTask,
    ValidatedDefinition,
)
from flowforge.core.directory import Directory, UserId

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
                arrived = {t.arrived_via: t for t in [*resting, token] if t.node_id == node.id}
                if len(arrived) < len(defn.incoming[node.id]):
                    resting.append(token)
                    continue
                joined = {t.id for t in arrived.values()}
                resting = [t for t in resting if t.id not in joined]
                if len(joined) > 1:
                    events.append(TokensJoined(node.id))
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
    raise NotImplementedError


def apply(
    defn: ValidatedDefinition, directory: Directory, state: InstanceState, command: Command
) -> Step:
    raise NotImplementedError
