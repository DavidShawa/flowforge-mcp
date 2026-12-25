"""What a request is at one moment, what can be done to it, and what then happens. Only values."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal, NewType

from flowforge.core.definition import Scalar
from flowforge.core.directory import UserId

InstanceId = NewType("InstanceId", str)
TokenId = NewType("TokenId", str)
TaskId = NewType("TaskId", str)

InstanceStatus = Literal["running", "returned", "completed"]
TaskStatus = Literal["pending", "approved", "rejected", "cancelled"]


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
    status: TaskStatus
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
    status: InstanceStatus
    round: int
    next_seq: int  # source of token and task ids, which keeps the engine pure
    tokens: tuple[Token, ...]
    tasks: tuple[Task, ...]
    # The round in which the request last began at the start event. Approvals from before it do not
    # count any more.
    path_from_round: int = 1

    @property
    def started_again(self) -> bool:
        """Whether the last resubmission did that."""
        return 1 < self.round == self.path_from_round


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
class InstanceRerouted:
    """The request begins again at the start event. Follows its InstanceResubmitted."""

    changed_fields: frozenset[str]  # those that a condition reads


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
    | InstanceRerouted
    | InstanceCompleted
)


def notified_in(events: Iterable[Event]) -> list[Notified]:
    return [event for event in events if isinstance(event, Notified)]
