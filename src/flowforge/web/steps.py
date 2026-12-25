"""One request, replayed from its audit log step by step. Read-only."""

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from flowforge.audit_detail import Change, StoredEvent
from flowforge.core.definition import Scalar
from flowforge.core.replay import ReplayFrame, Start
from flowforge.core.state import (
    Approve,
    Event,
    FlowTaken,
    InstanceId,
    InstanceRerouted,
    InstanceResubmitted,
    InstanceStatus,
    Notified,
    Reject,
    Resubmit,
    Token,
    Transfer,
    notified_in,
)
from flowforge.store import (
    InstanceRecord,
    Tx,
    Unverifiable,
    Verdict,
    verify_instance,
)
from flowforge.store.history import NO_START, OTHER_COMPANY, UNREADABLE
from flowforge.web.board import StepBoard, steps_of
from flowforge.web.fitting import those_that_fit

MAX_STEPS = 100

Cause = Literal["no_start", "unreadable", "other_company"]
CAUSES: dict[str, Cause] = {
    NO_START: "no_start",
    UNREADABLE: "unreadable",
    OTHER_COMPANY: "other_company",
}


class Command(BaseModel):
    kind: Literal["start", "approve", "reject", "resubmit", "transfer"]
    at: datetime
    actor_id: str
    node_id: str | None = None  # the step that was decided or handed over
    comment: str | None = None
    receiver: str | None = None  # only for a transfer
    changes: dict[str, Change] | None = None  # to the form, by field. Only for a resubmission


class TokenBoard(BaseModel):
    id: str
    node_id: str


class Situation(BaseModel):
    """The request as it was after a step, in the shape of a `RequestBoard`."""

    status: InstanceStatus
    round: int
    path_from_round: int
    form: dict[str, Scalar]
    tokens: list[TokenBoard]
    steps: list[StepBoard]
    taken: list[str]  # ids of the flows since it last began at the start event
    taken_before: list[str]  # and of those between then and the time it began before that
    notified: dict[str, list[str]]  # user ids by node, over all rounds


class Step(BaseModel):
    no: int  # 1 is the start
    command: Command
    before: list[TokenBoard]
    events: list[StoredEvent]  # what the engine then did, as in the audit log
    after: Situation


class Replay(BaseModel):
    """Whether the audit log alone leads to what is stored, and every step on the way."""

    request_id: str
    result: Literal["matched", "mismatched", "unverifiable"]
    cause: Cause | None  # why it is unverifiable
    reasons: list[str]  # in words, also for a mismatch
    form_from_log: bool  # False when only the stored request knows its first form
    total_steps: int
    steps: list[Step]  # oldest first. The newest of them, when they are too many


@dataclass(frozen=True)
class _Moment:
    no: int
    at: datetime
    frame: ReplayFrame
    taken: tuple[FlowTaken, ...]
    taken_before: tuple[FlowTaken, ...]
    notified: tuple[Notified, ...]


class _Moments:
    """Collects the frames of a replay, and what the request had gone through by then."""

    def __init__(self) -> None:
        self.newest: deque[_Moment] = deque(maxlen=MAX_STEPS)
        self._no = 0
        self._taken: tuple[FlowTaken, ...] = ()
        self._before: tuple[FlowTaken, ...] = ()
        self._notified: tuple[Notified, ...] = ()

    def add(self, at: datetime, frame: ReplayFrame) -> None:
        if any(isinstance(event, InstanceRerouted) for event in frame.events):
            self._taken, self._before = (), self._taken
        self._no += 1
        self._taken += tuple(event for event in frame.events if isinstance(event, FlowTaken))
        self._notified += tuple(notified_in(frame.events))
        self.newest.append(_Moment(self._no, at, frame, self._taken, self._before, self._notified))


def read_steps(tx: Tx, instance_id: InstanceId) -> Replay:
    """From one replay, which also gives the verdict. Raises NOT_FOUND."""
    moments = _Moments()
    checked = verify_instance(tx, instance_id, moments.add)
    if isinstance(checked.history, Unverifiable):
        return _replay(checked.verdict, 0, [])
    newest = reversed(moments.newest)
    steps = list(those_that_fit(_step(checked.record, moment) for moment in newest))
    return _replay(checked.verdict, len(checked.history.at), steps[::-1])


def _replay(verdict: Verdict, total: int, steps: list[Step]) -> Replay:
    causes = [CAUSES[reason] for reason in verdict.reasons if reason in CAUSES]
    return Replay(
        request_id=verdict.instance_id,
        result=verdict.result,
        cause=next(iter(causes), None),
        reasons=list(verdict.reasons),
        form_from_log=verdict.form_from_log,
        total_steps=total,
        steps=steps,
    )


def _step(record: InstanceRecord, moment: _Moment) -> Step:
    frame, state = moment.frame, moment.frame.after_state
    return Step(
        no=moment.no,
        command=_command(moment),
        before=_tokens(frame.before_tokens),
        events=list(frame.events),
        after=Situation(
            status=state.status,
            round=state.round,
            path_from_round=state.path_from_round,
            form=dict(state.form),
            tokens=_tokens(state.tokens),
            steps=steps_of(state, record.defn, moment.taken),
            taken=[flow.flow_id for flow in moment.taken],
            taken_before=[flow.flow_id for flow in moment.taken_before],
            notified={sent.node_id: sorted(sent.recipients) for sent in moment.notified},
        ),
    )


def _tokens(tokens: tuple[Token, ...]) -> list[TokenBoard]:
    return [TokenBoard(id=token.id, node_id=token.node_id) for token in tokens]


def _command(moment: _Moment) -> Command:
    at, command = moment.at, moment.frame.command
    match command:
        case Start(actor=actor):
            return Command(kind="start", at=at, actor_id=actor)
        case Resubmit(actor=actor):
            changes = _changes(moment.frame.events)
            return Command(kind="resubmit", at=at, actor_id=actor, changes=changes)
    kinds: dict[type, Literal["approve", "reject", "transfer"]] = {
        Approve: "approve",
        Reject: "reject",
        Transfer: "transfer",
    }
    tasks = {task.id: task.node_id for task in moment.frame.after_state.tasks}
    return Command(
        kind=kinds[type(command)],
        at=at,
        actor_id=command.actor,
        node_id=tasks[command.task_id],
        comment=command.comment,
        receiver=command.receiver if isinstance(command, Transfer) else None,
    )


def _changes(events: tuple[Event, ...]) -> dict[str, Change]:
    """A resubmission always begins with the event that has both forms."""
    [resubmitted, *_] = events
    assert isinstance(resubmitted, InstanceResubmitted)
    before, after = resubmitted.before, resubmitted.after
    return {
        name: Change(before=before.get(name), after=after.get(name))
        for name in {**before, **after}
        if before.get(name) != after.get(name)
    }
