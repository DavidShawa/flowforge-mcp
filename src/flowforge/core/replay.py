"""Run a request again from its first form and its commands, one frame at a time."""

from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, fields

from flowforge.core import engine
from flowforge.core.definition import Scalar, ValidatedDefinition
from flowforge.core.directory import Directory, UserId
from flowforge.core.state import Command, Event, InstanceId, InstanceState, Task, Token


@dataclass(frozen=True)
class Start:
    """What the applicant did before any command could be given."""

    actor: UserId
    form: Mapping[str, Scalar]


@dataclass(frozen=True)
class ReplayFrame:
    command: Start | Command
    before_tokens: tuple[Token, ...]
    events: tuple[Event, ...]
    after_state: InstanceState


def replay(
    defn: ValidatedDefinition,
    directory: Directory,
    instance_id: InstanceId,
    applicant: UserId,
    initial_form: Mapping[str, Scalar],
    commands: Iterable[Command],
) -> Iterator[ReplayFrame]:
    """The start, then one frame for each command. Raises DomainError at a command that the engine
    refuses, after the frames before it."""
    state, events = engine.start(defn, directory, instance_id, applicant, initial_form)
    yield ReplayFrame(Start(applicant, initial_form), (), events, state)
    for command in commands:
        before = state.tokens
        state, events = engine.apply(defn, directory, state, command)
        yield ReplayFrame(command, before, events, state)


def differences(stored: InstanceState, replayed: InstanceState) -> list[str]:
    """Where two states of one request differ, in words. Empty when they are equal."""
    found = [
        _differs(field.name, getattr(stored, field.name), getattr(replayed, field.name))
        for field in fields(InstanceState)
        if field.name not in ("form", "tasks")
        and getattr(stored, field.name) != getattr(replayed, field.name)
    ]
    # As text, because True equals 1 in Python.
    forms = [repr(sorted(state.form.items())) for state in (stored, replayed)]
    if forms[0] != forms[1]:
        found.append(_differs("form", *forms))
    return found + _task_differences(stored.tasks, replayed.tasks)


def notification_differences(
    stored: Mapping[str, Counter[UserId]], replayed: Mapping[str, Counter[UserId]]
) -> list[str]:
    """Where two records of who was notified differ, in words. Each has, by node, how many times
    each person was. A name is there as often as that."""
    lists = (
        (node_id, *(sorted(sent.get(node_id, Counter()).elements()) for sent in (stored, replayed)))
        for node_id in dict.fromkeys([*stored, *replayed])
    )
    return [
        _differs(f"notified by {node}", one, other) for node, one, other in lists if one != other
    ]


def _task_differences(stored: tuple[Task, ...], replayed: tuple[Task, ...]) -> list[str]:
    ids = [task.id for task in stored], [task.id for task in replayed]
    if ids[0] != ids[1]:
        return [_differs("tasks", *ids)]
    return [
        _differs(f"{field.name} of {one.id}", getattr(one, field.name), getattr(other, field.name))
        for one, other in zip(stored, replayed, strict=True)
        if one != other
        for field in fields(Task)
        if getattr(one, field.name) != getattr(other, field.name)
    ]


def _differs(what: str, stored: object, replayed: object) -> str:
    return f"{what} is {_shown(stored)}, and the replay gives {_shown(replayed)}"


def _shown(value: object) -> str:
    return repr(sorted(value) if isinstance(value, frozenset) else value)
