import reprlib
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from itertools import chain
from typing import Any, Literal

from pydantic import BaseModel

from flowforge.core.definition import (
    ApplicantManager,
    Condition,
    EndEvent,
    ExclusiveGateway,
    FormField,
    ParallelGateway,
    ProcessDefinition,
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
from flowforge.core.directory import Directory, Role
from flowforge.core.engine import advance
from flowforge.core.form import listed, mismatch
from flowforge.core.state import FlowTaken, Token, TokenId

MAX_MOVES = 100_000  # over all paths together, because a path costs what its tokens do
# Two tokens on one node already prove a defect. Without a cap they can double at every fork.
MAX_VISITS_PER_NODE = 4
MAX_REPORTED_RUNS = 256


class IssueCode(StrEnum):
    DUPLICATE_ID = "DUPLICATE_ID"
    DANGLING_FLOW = "DANGLING_FLOW"
    START_EVENT_COUNT = "START_EVENT_COUNT"
    NO_END_EVENT = "NO_END_EVENT"
    INVALID_FLOW_COUNT = "INVALID_FLOW_COUNT"
    UNREACHABLE_NODE = "UNREACHABLE_NODE"
    DEAD_END_NODE = "DEAD_END_NODE"
    CYCLE = "CYCLE"
    MISSING_DEFAULT_FLOW = "MISSING_DEFAULT_FLOW"
    MISSING_CONDITION = "MISSING_CONDITION"
    UNEXPECTED_CONDITION = "UNEXPECTED_CONDITION"
    UNKNOWN_FIELD = "UNKNOWN_FIELD"
    OPTIONAL_CONDITION_FIELD = "OPTIONAL_CONDITION_FIELD"
    OPERATOR_TYPE_MISMATCH = "OPERATOR_TYPE_MISMATCH"
    UNKNOWN_ROLE = "UNKNOWN_ROLE"
    UNKNOWN_USER = "UNKNOWN_USER"
    MIXED_PARALLEL_GATEWAY = "MIXED_PARALLEL_GATEWAY"
    PARALLEL_JOIN_STARVED = "PARALLEL_JOIN_STARVED"
    PARALLEL_EXTRA_TOKEN = "PARALLEL_EXTRA_TOKEN"
    TOO_MANY_PATHS = "TOO_MANY_PATHS"


class Issue(BaseModel):
    code: IssueCode
    element_id: str | None
    message: str
    hint: str | None = None


@dataclass(frozen=True)
class FlowLimit:
    """Upper bounds only: a node that lacks a flow is unreachable or a dead end instead."""

    incoming: int | None
    outgoing: int
    hint: str


ONE_WAY_OUT = FlowLimit(
    None, 1, "Put an exclusiveGateway (choose one) or a parallelGateway (take all) after it."
)
FLOW_LIMITS: Mapping[str, FlowLimit] = {
    "startEvent": FlowLimit(0, 1, "Remove flows into the start event, and branch after it."),
    "userTask": ONE_WAY_OUT,
    "sendTask": ONE_WAY_OUT,
    "endEvent": FlowLimit(None, 0, "Remove flows that leave the end event."),
}


ORDERED = frozenset({"eq", "ne", "gt", "gte", "lt", "lte", "in"})
DISCRETE = frozenset({"eq", "ne", "in"})
OPERATORS: Mapping[str, frozenset[str]] = {
    "string": DISCRETE,
    "number": ORDERED,
    "boolean": frozenset({"eq", "ne"}),
    "date": ORDERED,
    "enum": DISCRETE,
}

MEETING_POINT = "a task, or an exclusiveGateway whose only outgoing flow is its default_flow"


class Choice(BaseModel):
    gateway: str
    flow: str


class Run(BaseModel):
    """One path through the process, with every exclusive gateway on it fixed to one branch."""

    choices: list[Choice]  # in the order the gateways were reached
    entered: list[str]  # node ids after the start event, once per token that entered
    route: list[str]  # ids of the flows taken, in order
    waiting_at: list[str]  # joins that still wait for a token when nothing else can move
    ends_reached: int  # how many tokens arrived at an end event. More than one is a defect
    outcome: Literal["completed", "starved", "ended_twice"]  # starved, if it is both


LevelName = Literal["references", "graph", "pairing", "conditions_and_people"]


class Level(BaseModel):
    name: LevelName
    outcome: Literal["passed", "failed", "skipped"]  # skipped, if an earlier level has to pass
    duration_ms: float
    issues: list[Issue]


class ExplorationReport(BaseModel):
    """What the checks before publishing did. Only the durations differ between two calls."""

    levels: list[Level]
    # The first MAX_REPORTED_RUNS. A later one that is the first to show a defect is here too, in
    # place of a sound one.
    runs: list[Run]
    runs_explored: int
    branches_ruled_out: int  # times a branch was left out because no form could take it there
    all_explored: bool
    moves_used: int
    max_moves: int = MAX_MOVES


@dataclass(frozen=True)
class _Walk:
    choices: tuple[SequenceFlow, ...]  # in the order the gateways were reached
    untried: tuple[tuple[SequenceFlow, ...], ...]  # choices that begin the paths beside this one
    ruled_out: int
    entered: tuple[str, ...]  # node ids, once per token that entered
    route: tuple[str, ...]  # flow ids
    waiting: tuple[Token, ...]  # left at joins when nothing else can move
    moves: int


@dataclass(frozen=True)
class _Paths:
    issues: list[Issue]
    runs: list[Run]
    explored: int
    ruled_out: int
    all_explored: bool
    moves: int


NO_PATHS = _Paths([], [], 0, 0, False, 0)


def validate(defn: ProcessDefinition, directory: Directory) -> ValidatedDefinition | list[Issue]:
    levels = explore(defn, directory).levels
    return [issue for level in levels for issue in level.issues] or ValidatedDefinition(defn)


def explore(defn: ProcessDefinition, directory: Directory) -> ExplorationReport:
    """Run every check. A level that needs an earlier one to hold is skipped when that one failed,
    so one mistake is not reported many times."""
    graph = ValidatedDefinition(defn)
    paths = NO_PATHS

    def pairing() -> list[Issue]:
        nonlocal paths
        paths = _every_path(graph)
        return paths.issues

    references = _level("references", lambda: [*_duplicate_ids(defn), *_dangling_flows(defn)])
    connected = not references.issues
    shape = _level("graph", lambda: _graph_issues(graph), connected)
    levels = [
        references,
        shape,
        _level("pairing", pairing, connected and not shape.issues),
        _level("conditions_and_people", lambda: _rule_issues(graph, directory), connected),
    ]
    return ExplorationReport(
        levels=levels,
        runs=paths.runs,
        runs_explored=paths.explored,
        branches_ruled_out=paths.ruled_out,
        all_explored=paths.all_explored,
        moves_used=paths.moves,
    )


def _level(name: LevelName, check: Callable[[], list[Issue]], can_run: bool = True) -> Level:
    if not can_run:
        return Level(name=name, outcome="skipped", duration_ms=0, issues=[])
    began = time.perf_counter()
    issues = check()
    spent = (time.perf_counter() - began) * 1000
    return Level(
        name=name, outcome="failed" if issues else "passed", duration_ms=spent, issues=issues
    )


def _graph_issues(graph: ValidatedDefinition) -> list[Issue]:
    return [
        *_event_counts(graph.definition),
        *_unconnected_nodes(graph),
        *_flow_counts(graph),
        *_cycles(graph),
        *_mixed_parallel_gateways(graph),
    ]


def _rule_issues(graph: ValidatedDefinition, directory: Directory) -> list[Issue]:
    return [
        *_default_flows(graph),
        *_unexpected_conditions(graph),
        *_condition_operands(graph.definition),
        *_people(graph.definition, directory),
    ]


def _duplicate_ids(defn: ProcessDefinition) -> Iterator[Issue]:
    for element_id, count in Counter(e.id for e in chain(defn.nodes, defn.flows)).items():
        if count > 1:
            yield Issue(
                code=IssueCode.DUPLICATE_ID,
                element_id=element_id,
                message=f"{count} elements share the id '{element_id}'.",
                hint="Give every node and every flow its own id. They share one id space.",
            )


def _dangling_flows(defn: ProcessDefinition) -> Iterator[Issue]:
    node_ids = {node.id for node in defn.nodes}
    for flow in defn.flows:
        for end, node_id in (("source", flow.source), ("target", flow.target)):
            if node_id not in node_ids:
                yield Issue(
                    code=IssueCode.DANGLING_FLOW,
                    element_id=flow.id,
                    message=f"The {end} of flow '{flow.id}' is '{node_id}', which is not a node.",
                    hint=f"Set {end} to an existing node id, or add the node '{node_id}'.",
                )


def _event_counts(defn: ProcessDefinition) -> Iterator[Issue]:
    starts = [node.id for node in defn.nodes if isinstance(node, StartEvent)]
    if not starts:
        yield Issue(
            code=IssueCode.START_EVENT_COUNT,
            element_id=None,
            message="The process has no start event.",
            hint="Add one startEvent with a flow to the first step.",
        )
    for extra in starts[1:]:
        yield Issue(
            code=IssueCode.START_EVENT_COUNT,
            element_id=extra,
            message=f"'{extra}' is an extra start event. The process already has '{starts[0]}'.",
            hint="Keep exactly one startEvent.",
        )
    if not any(isinstance(node, EndEvent) for node in defn.nodes):
        yield Issue(
            code=IssueCode.NO_END_EVENT,
            element_id=None,
            message="The process has no end event.",
            hint="Add an endEvent and lead the last step to it.",
        )


def _unconnected_nodes(graph: ValidatedDefinition) -> Iterator[Issue]:
    """In a graph without cycles, some node lacks a flow whenever any node cannot be reached or
    cannot finish. Naming that node, not everything beyond it, points at the actual gap."""
    nodes = graph.nodes.values()
    has_start = any(isinstance(node, StartEvent) for node in nodes)
    has_end = any(isinstance(node, EndEvent) for node in nodes)
    for node in nodes:
        if has_start and not isinstance(node, StartEvent) and not graph.incoming[node.id]:
            yield Issue(
                code=IssueCode.UNREACHABLE_NODE,
                element_id=node.id,
                message=f"No flow leads to '{node.id}', so the process never gets there.",
                hint="Add a flow that targets it, or remove the node.",
            )
        if has_end and not isinstance(node, EndEvent) and not graph.outgoing[node.id]:
            yield Issue(
                code=IssueCode.DEAD_END_NODE,
                element_id=node.id,
                message=f"No flow leaves '{node.id}', so the process never finishes from there.",
                hint="Add a flow from it to the next step or to an end event.",
            )


def _flow_counts(graph: ValidatedDefinition) -> Iterator[Issue]:
    for node in graph.nodes.values():
        limit = FLOW_LIMITS.get(node.type)
        if limit is None:
            continue
        for direction, flows, most in (
            ("incoming", graph.incoming[node.id], limit.incoming),
            ("outgoing", graph.outgoing[node.id], limit.outgoing),
        ):
            if most is not None and len(flows) > most:
                yield Issue(
                    code=IssueCode.INVALID_FLOW_COUNT,
                    element_id=node.id,
                    message=f"{node.type} '{node.id}' has {len(flows)} {direction} flows "
                    f"({listed(f.id for f in flows)}), but {most} allowed.",
                    hint=limit.hint,
                )


def _cycles(graph: ValidatedDefinition) -> Iterator[Issue]:
    """Depth-first from the start event, so the flow reported is the one that leads back."""

    def onward(node_id: str) -> Iterator[SequenceFlow]:
        # Flows into a start or out of an end event are already INVALID_FLOW_COUNT.
        if not isinstance(graph.nodes[node_id], EndEvent):
            for flow in graph.outgoing[node_id]:
                if not isinstance(graph.nodes[flow.target], StartEvent):
                    yield flow

    done: set[str] = set()
    for root in sorted(graph.nodes, key=lambda n: not isinstance(graph.nodes[n], StartEvent)):
        if root in done:
            continue
        path = {root: onward(root)}
        while path:
            node_id, flows = next(reversed(path.items()))
            flow = next(flows, None)
            if flow is None:
                done.add(node_id)
                del path[node_id]
            elif flow.target in path:
                trail = list(path)
                loop = [*trail[trail.index(flow.target) :], flow.target]
                yield Issue(
                    code=IssueCode.CYCLE,
                    element_id=flow.id,
                    message=f"Flow '{flow.id}' leads from '{node_id}' back to '{flow.target}': "
                    f"{listed(loop, ' -> ')}.",
                    hint="Send it forward to a later step or an end event. A process has no loops.",
                )
            elif flow.target not in done:
                path[flow.target] = onward(flow.target)


def _mixed_parallel_gateways(graph: ValidatedDefinition) -> Iterator[Issue]:
    for node in graph.nodes.values():
        incoming, outgoing = graph.incoming[node.id], graph.outgoing[node.id]
        into, out = len(incoming), len(outgoing)
        if isinstance(node, ParallelGateway) and into and out and (into == 1) == (out == 1):
            if into == 1:
                hint = (
                    "Add the parallel branch that is missing. If there is none, remove "
                    f"'{node.id}' and '{outgoing[0].id}', and set the target of "
                    f"'{incoming[0].id}' to '{outgoing[0].target}'."
                )
            else:
                hint = (
                    f"Let '{node.id}' only fork. If only one of the branches that enter it is ever "
                    f"taken, let them meet at {MEETING_POINT}, and lead that to '{node.id}'. If "
                    "they run in parallel, join them with a parallelGateway of their own first, "
                    f"and lead that to '{node.id}'."
                )
            yield Issue(
                code=IssueCode.MIXED_PARALLEL_GATEWAY,
                element_id=node.id,
                message=f"Parallel gateway '{node.id}' has {into} incoming and {out} outgoing "
                "flows, so it is neither a fork nor a join.",
                hint=hint,
            )


def _default_flow_hint(gateway_id: str, outgoing: Iterable[SequenceFlow]) -> str:
    if free := [flow.id for flow in outgoing if flow.condition is None]:
        return f"Set default_flow to a flow without a condition: {listed(free)}."
    return (
        f"Add a flow without a condition from '{gateway_id}' to the step that follows when no "
        "condition holds, and set default_flow to its id."
    )


def _default_flows(graph: ValidatedDefinition) -> Iterator[Issue]:
    for node in graph.nodes.values():
        outgoing = graph.outgoing[node.id]
        if not isinstance(node, ExclusiveGateway) or not outgoing:
            continue
        if node.default_flow not in {flow.id for flow in outgoing}:
            # Which flow was meant as the default is unknown, so none can be blamed for
            # having no condition yet.
            yield Issue(
                code=IssueCode.MISSING_DEFAULT_FLOW,
                element_id=node.id,
                message=f"default_flow '{node.default_flow}' does not leave gateway '{node.id}'.",
                hint=_default_flow_hint(node.id, outgoing),
            )
            continue
        for flow in outgoing:
            if flow.id != node.default_flow and flow.condition is None:
                yield Issue(
                    code=IssueCode.MISSING_CONDITION,
                    element_id=flow.id,
                    message=f"Flow '{flow.id}' leaves exclusive gateway '{node.id}' without a "
                    "condition and is not its default flow.",
                    hint="Add a condition to the flow, or make it the gateway's default_flow.",
                )


def _unexpected_conditions(graph: ValidatedDefinition) -> Iterator[Issue]:
    for flow in graph.definition.flows:
        source = graph.nodes[flow.source]
        if flow.condition is None:
            continue
        if not isinstance(source, ExclusiveGateway):
            why = f"starts at {source.type} '{source.id}', and only exclusive gateways choose"
            hint = (
                f"If '{flow.target}' depends on the condition, put an exclusiveGateway between "
                f"'{source.id}' and '{flow.target}'. Move the condition to its flow to "
                f"'{flow.target}', and lead its default_flow to the step that follows when the "
                "condition does not hold. Otherwise remove the condition."
            )
        elif source.default_flow == flow.id:
            why = f"is the default flow of '{source.id}', taken when no condition holds"
            hint = (
                f"{_default_flow_hint(source.id, graph.outgoing[source.id])} Keep the condition. "
                "Remove it only when this flow is meant for every request that meets none of the "
                "other conditions."
            )
        else:
            continue
        yield Issue(
            code=IssueCode.UNEXPECTED_CONDITION,
            element_id=flow.id,
            message=f"Flow '{flow.id}' has a condition but {why}.",
            hint=hint,
        )


def _condition_operands(defn: ProcessDefinition) -> Iterator[Issue]:
    fields = {field.name: field for field in defn.form_fields}
    for flow in defn.flows:
        condition = flow.condition
        if condition is None:
            continue
        field = fields.get(condition.field)
        if field is None:
            yield Issue(
                code=IssueCode.UNKNOWN_FIELD,
                element_id=flow.id,
                message=f"The condition on '{flow.id}' reads '{condition.field}', which is not a "
                "form field.",
                hint=f"If the form should ask for it, add '{condition.field}' to form_fields. If "
                f"another field is meant, use one of: {listed(fields)}.",
            )
            continue
        if not field.required:
            yield Issue(
                code=IssueCode.OPTIONAL_CONDITION_FIELD,
                element_id=flow.id,
                message=f"The condition on '{flow.id}' reads '{field.name}', which is optional. An "
                "applicant who leaves it out never meets the condition.",
                hint=f"Set required to true on the form field '{field.name}', or read a field "
                "that is required.",
            )
        operators = OPERATORS[field.type]
        values = _values_of(condition)
        types = _fitting_types(field, condition.op, values)
        if condition.op not in operators:
            yield Issue(
                code=IssueCode.OPERATOR_TYPE_MISMATCH,
                element_id=flow.id,
                message=f"The condition on '{flow.id}' uses '{condition.op}' on {field.type} "
                f"field '{field.name}'.",
                hint=_operand_hint(
                    field, condition.op, f"use one of: {listed(sorted(operators))}", types
                ),
            )
        if wrong := [value for value in values if mismatch(field, value)]:
            yield Issue(
                code=IssueCode.OPERATOR_TYPE_MISMATCH,
                element_id=flow.id,
                message=f"The condition on '{flow.id}' compares {field.type} field "
                f"'{field.name}' with {reprlib.repr(wrong if len(wrong) > 1 else wrong[0])}.",
                hint=_operand_hint(field, condition.op, f"use {mismatch(field, wrong[0])}", types),
            )


def _operand_hint(field: FormField, op: str, keep_type: str, types: list[str]) -> str:
    """An agent takes the first advice. When the type cannot carry the operator, the type is wrong:
    another operator would be valid, and mean something else."""
    change = f"change the type of '{field.name}' to {' or '.join(types)}"
    if not types:
        return f"{_sentence(keep_type)}."
    if op in OPERATORS[field.type]:
        return f"{_sentence(keep_type)}. Or {change}."
    return (
        f"{_sentence(change)}, and keep the operator '{op}'. Only if the rule is not about size "
        f"or order, keep the type and {keep_type}."
    )


def _sentence(text: str) -> str:
    return text[0].upper() + text[1:]  # str.capitalize() would change the names in the text


def _fitting_types(field: FormField, op: str, values: list[Scalar]) -> list[str]:
    """Other field types that carry the condition as it stands."""
    supporting = [
        field.model_copy(update={"type": name})
        for name, operators in OPERATORS.items()
        if name not in (field.type, "enum") and op in operators
    ]
    fitting: list[str] = [
        f.type for f in supporting if not any(mismatch(f, value) for value in values)
    ]
    if not fitting and op not in OPERATORS[field.type] | DISCRETE:
        return ["number"]
    return fitting


def _people(defn: ProcessDefinition, directory: Directory) -> Iterator[Issue]:
    for node in defn.nodes:
        rule: RecipientRule
        match node:
            case UserTask(assignee=rule) | SendTask(recipients=rule):
                pass
            case _:
                continue
        match rule:
            case RoleRule(role=role) if role not in set(Role):
                yield Issue(
                    code=IssueCode.UNKNOWN_ROLE,
                    element_id=node.id,
                    message=f"'{node.id}' names the role '{role}', which does not exist.",
                    hint=f"The roles are: {listed(Role)}. Use one only if it means the same "
                    'people. For one person, use {"kind": "user", "user_id": ...}. If neither '
                    "fits, ask the user.",
                )
            case UserRule(user_id=user_id) if user_id not in directory.users:
                yield Issue(
                    code=IssueCode.UNKNOWN_USER,
                    element_id=node.id,
                    message=f"'{node.id}' names the user '{user_id}', who does not exist.",
                    hint=f"The users are: {listed(sorted(directory.users))}. If the person is not "
                    "among them, ask the user.",
                )


def _usable_conditions(defn: ProcessDefinition) -> Mapping[str, Condition]:
    """By flow id. A condition that is itself a mistake tells nothing, because its correction may
    mean anything."""
    wrong = {issue.element_id for issue in _condition_operands(defn)}
    return {f.id: f.condition for f in defn.flows if f.condition and f.id not in wrong}


def _values_of(condition: Condition) -> list[Scalar]:
    return condition.value if isinstance(condition.value, list) else [condition.value]


class _FormSets:
    """Sets of forms, each as one number, so that to combine two of them is one operation however
    many values the conditions list.

    Conditions tell only so many values of a field apart: each one that they name, and what lies
    between two neighbours. Each of these has a bit, in the order of the values, and a form set has
    the bits of the values that its forms can have. The fields lie side by side in the number.

    Numbers and dates are taken as dense, so there is always a value between two others. For dates
    that keeps a branch that no date can take, and never drops one that a date can.
    """

    def __init__(self, defn: ProcessDefinition, conditions: Iterable[Condition]) -> None:
        named: defaultdict[str, set[Any]] = defaultdict(set)
        for condition in conditions:
            named[condition.field].update(_values_of(condition))
        self._places: dict[str, Mapping[Any, int]] = {}  # of the bit of a value, by field
        self._fields: dict[str, int] = {}  # by name, the bits of all values that it can have
        self._lowest = 0  # of each field, the lowest bit
        self._guards = 0  # of each field, a bit above its highest that is in no form set
        start = 0
        for field in defn.form_fields:
            if field.name not in named:
                continue
            values = named[field.name] | set(self._only_values(field) or ())
            if field.min is not None:
                values.add(field.min)
            places = {value: start + 2 * i + 1 for i, value in enumerate(sorted(values))}
            guard = start + 2 * len(values) + 1
            self._places[field.name] = places
            self._fields[field.name] = self._possible(field, places, start, guard)
            self._lowest |= 1 << start
            self._guards |= 1 << guard
            start = guard + 1
        self.every = sum(self._fields.values())

    @staticmethod
    def _only_values(field: FormField) -> list[Any] | None:
        """None when it can also have values that no condition names."""
        return [False, True] if field.type == "boolean" else field.options

    def _possible(self, field: FormField, places: Mapping[Any, int], start: int, guard: int) -> int:
        only = self._only_values(field)
        if only is not None:
            return _bits(places[value] for value in only)
        return _span(start if field.min is None else places[field.min], guard)

    def meeting(self, condition: Condition) -> int:
        """The bits of the values of its field that meet a condition."""
        places, possible = self._places[condition.field], self._fields[condition.field]
        at = [places[value] for value in _values_of(condition)]
        match condition.op:
            case "eq" | "in":
                return possible & _bits(at)
            case "ne":
                return possible & ~_bits(at)
            case "lt":
                return possible & _span(0, at[0])
            case "lte":
                return possible & _span(0, at[0] + 1)
            case "gt":
                return possible & ~_span(0, at[0] + 1)
            case "gte":
                return possible & ~_span(0, at[0])

    def failing(self, condition: Condition) -> int:
        return self._fields[condition.field] & ~self.meeting(condition)

    def has_any(self, forms: int) -> bool:
        """Whether some value is left for every field. To take one away from a field that has none
        borrows from the guard bit above it."""
        return ((forms | self._guards) - self._lowest) & self._guards == self._guards


def _span(first: int, end: int) -> int:
    return (1 << end) - (1 << first)


def _bits(places: Iterable[int]) -> int:
    """In one go, because to add them one by one would copy the whole number for each."""
    some = list(places)
    octets = bytearray(max(some, default=0) // 8 + 1)
    for place in some:
        octets[place // 8] |= 1 << place % 8
    return int.from_bytes(octets, "little")


def _forms_by_branch(
    graph: ValidatedDefinition, conditions: Mapping[str, Condition], sets: _FormSets
) -> Mapping[str, int]:
    """The forms that take a branch: those that meet its condition and none before it."""
    forms = {flow.id: sets.every for flow in graph.definition.flows}
    for gateway in graph.nodes.values():
        if not isinstance(gateway, ExclusiveGateway):
            continue
        branches = [flow.id for flow in graph.outgoing[gateway.id]]
        if gateway.default_flow not in branches:
            continue
        so_far = sets.every
        for flow_id in branches:
            if flow_id == gateway.default_flow:
                continue
            forms[flow_id] = so_far
            if condition := conditions.get(flow_id):
                forms[flow_id] &= ~sets.failing(condition)
                so_far &= ~sets.meeting(condition)
        forms[gateway.default_flow] = so_far
    return forms


def _every_path(graph: ValidatedDefinition) -> _Paths:
    """Walk every combination of exclusive branches that a request can take."""
    # With a single token nothing can go wrong, so there the walks only serve the report.
    has_forks = any(isinstance(node, ParallelGateway) for node in graph.nodes.values())
    walker = _Walker(graph)
    issues: dict[tuple[IssueCode, str | None], Issue] = {}
    runs: list[Run] = []
    untried: list[tuple[SequenceFlow, ...]] = [()]
    explored = ruled_out = moves = 0
    while untried and moves < MAX_MOVES and (has_forks or explored < MAX_REPORTED_RUNS):
        walk = walker.walk(untried.pop())
        explored += 1
        ruled_out += walk.ruled_out
        # A branch left out costs one move. To walk it cost more, so what was within the limit is.
        moves += walk.moves + walk.ruled_out
        untried += walk.untried
        known = len(issues)
        for issue in chain(_starved_joins(graph, walk), _extra_tokens(graph, walk)):
            issues.setdefault((issue.code, issue.element_id), issue)
        if explored > MAX_REPORTED_RUNS:
            if len(issues) == known:
                continue
            sound = [place for place, run in enumerate(runs) if run.outcome == "completed"]
            if not sound:
                continue
            del runs[sound[-1]]
        runs.append(_run(graph, walk))
    found = list(issues.values())
    if untried and has_forks:
        found.append(
            Issue(
                code=IssueCode.TOO_MANY_PATHS,
                element_id=None,
                message="The exclusive gateways combine into too many paths to check on each that "
                "forks and joins pair up.",
                hint="Use fewer exclusive gateways, or split the process in two.",
            )
        )
    return _Paths(found, runs, explored, ruled_out, not untried, moves)


def _run(graph: ValidatedDefinition, walk: _Walk) -> Run:
    ends = len(_ends(graph, walk))
    return Run(
        choices=[Choice(gateway=flow.source, flow=flow.id) for flow in walk.choices],
        entered=list(walk.entered),
        route=list(walk.route),
        waiting_at=list(dict.fromkeys(token.node_id for token in walk.waiting)),
        ends_reached=ends,
        outcome="starved" if walk.waiting else "ended_twice" if ends > 1 else "completed",
    )


def _with_stops_at_send_tasks(graph: ValidatedDefinition) -> ValidatedDefinition:
    """Tokens pass send tasks inside one `advance()` call. With unjoined forks in a row they double
    at each one, so stop them there, where `_Walker` can cap them. Who approves makes no
    difference to it."""
    anyone = ApplicantManager(kind="applicant_manager")
    nodes = [
        UserTask(type="userTask", id=node.id, name=node.name, assignee=anyone)
        if isinstance(node, SendTask)
        else node
        for node in graph.definition.nodes
    ]
    return ValidatedDefinition(graph.definition.model_copy(update={"nodes": nodes}))


class _Walker:
    """Walks one path at a time, and leaves out the branches that no request can take.

    A form is fixed only from one approval to the next, because a request that is rejected can come
    back with another form, and gateways already passed are not decided again. So a branch is left
    out only when it contradicts what a gateway on the same stretch has answered. A stretch is what
    one token passes between two approvals, with the tokens it forks into.

    With the resubmission "reroute", the whole path is one stretch. A form with another value in a
    field that a gateway reads begins a new path, so all gateways of one path read the same values.
    """

    def __init__(self, graph: ValidatedDefinition) -> None:
        self._one_form = graph.definition.resubmission == "reroute"
        conditions = _usable_conditions(graph.definition)
        self._sets = _FormSets(graph.definition, conditions.values())
        self._forms = _forms_by_branch(graph, conditions, self._sets)
        self._source: Mapping[str | None, str] = {f.id: f.source for f in graph.definition.flows}
        self._send_tasks = {n.id for n in graph.nodes.values() if isinstance(n, SendTask)}
        self._graph = _with_stops_at_send_tasks(graph)
        self._start = next(n.id for n in graph.nodes.values() if isinstance(n, StartEvent))
        self._end = next(n.id for n in graph.nodes.values() if isinstance(n, EndEvent))

    def walk(self, prefix: tuple[SequenceFlow, ...]) -> _Walk:
        """Follow `prefix`, then the first possible branch of every gateway reached after it."""
        graph = self._graph
        choices = {flow.source: flow for flow in prefix}
        untried: list[tuple[SequenceFlow, ...]] = []
        ruled_out = 0
        visits: Counter[str] = Counter()
        entered: list[str] = []
        route: list[str] = []
        stretches: dict[str, str] = {}  # by node, named after the node where the stretch begins
        forms: dict[str, int] = {}  # those that can have come this far, by stretch

        def has_room(node_id: str) -> bool:
            visits[node_id] += 1
            return visits[node_id] <= MAX_VISITS_PER_NODE

        def stretch_along(flow_id: str | None) -> str:
            if self._one_form:
                return self._start
            node_id = self._source[flow_id]
            if node_id not in stretches:
                stretches[node_id] = node_id
                if isinstance(graph.nodes[node_id], ParallelGateway):
                    # Whichever token arrives last at a join takes the others along. If they come
                    # from different stretches, that can be any of them.
                    before = {stretch_along(flow.id) for flow in graph.incoming[node_id]}
                    if len(before) == 1:
                        stretches[node_id] = before.pop()
            return stretches[node_id]

        def choose(gateway: ExclusiveGateway, token: Token) -> None:
            nonlocal ruled_out
            stretch = stretches[gateway.id] = stretch_along(token.arrived_via)
            known = forms.get(stretch, self._sets.every)
            if gateway.id not in choices:
                outgoing = graph.outgoing[gateway.id]
                first, *others = [
                    f for f in outgoing if self._sets.has_any(known & self._forms[f.id])
                ]
                ruled_out += len(outgoing) - len(others) - 1
                untried.extend((*choices.values(), other) for other in others)
                choices[gateway.id] = first
            forms[stretch] = known & self._forms[choices[gateway.id].id]

        def decide(gateway: ExclusiveGateway, token: Token) -> SequenceFlow:
            # A second token at a gateway is a defect already, so it only follows the first.
            if gateway.id not in visits:
                choose(gateway, token)
            if has_room(gateway.id):
                return choices[gateway.id]
            # advance() cannot be stopped midway, so take the surplus token out through an end event
            return SequenceFlow(id="surplus", source=gateway.id, target=self._end)

        tokens: tuple[Token, ...] = (Token(TokenId("K0"), self._start, None),)
        released: frozenset[TokenId] = frozenset()
        next_seq = 1
        moves = 0
        while True:
            step = advance(graph, tokens, decide, next_seq, released)
            next_seq = step.next_seq
            moves += len(tokens) + len(step.events)
            taken = [event for event in step.events if isinstance(event, FlowTaken)]
            entered += [flow.target for flow in taken]
            route += [flow.flow_id for flow in taken if flow.flow_id in self._source]
            at_tasks = [t for t in step.tokens if isinstance(graph.nodes[t.node_id], UserTask)]
            at_joins = tuple(
                t for t in step.tokens if not isinstance(graph.nodes[t.node_id], UserTask)
            )
            if not at_tasks:
                return _Walk(
                    tuple(choices.values()),
                    tuple(untried),
                    ruled_out,
                    tuple(entered),
                    tuple(route),
                    at_joins,
                    moves,
                )
            for token in at_tasks:
                if token.node_id in self._send_tasks:
                    stretches.setdefault(token.node_id, stretch_along(token.arrived_via))
            leaving = tuple(t for t in at_tasks if has_room(t.node_id))
            released = frozenset(t.id for t in leaving)
            tokens = at_joins + leaving


def _when(run: _Walk) -> str:
    taken = listed(f"{flow.source} takes {flow.id}" for flow in run.choices)
    return f"when {taken}" if run.choices else "every time"


def _starved_joins(graph: ValidatedDefinition, run: _Walk) -> Iterator[Issue]:
    for join_id in dict.fromkeys(token.node_id for token in run.waiting):
        arrived = {token.arrived_via for token in run.waiting if token.node_id == join_id}
        missing = [flow.id for flow in graph.incoming[join_id] if flow.id not in arrived]
        after = graph.outgoing[join_id][0].target
        if isinstance(graph.nodes[after], ParallelGateway):
            around = f"lead it and '{join_id}' to {MEETING_POINT}, and only that to '{after}'"
        else:
            around = f"lead it to '{after}'"
        yield Issue(
            code=IssueCode.PARALLEL_JOIN_STARVED,
            element_id=join_id,
            message=f"Join '{join_id}' waits forever for a token on {listed(missing)}, "
            f"{_when(run)}.",
            hint="Every flow into a join must bring exactly one token on every path. A branch that "
            f"goes around the fork must also go around '{join_id}': {around}. Exclusive branches "
            f"that start after the fork must meet before '{join_id}': lead them all to "
            f"{MEETING_POINT}, and only that to '{join_id}'.",
        )


def _ends(graph: ValidatedDefinition, run: _Walk) -> list[str]:
    return [node_id for node_id in run.entered if isinstance(graph.nodes[node_id], EndEvent)]


def _extra_tokens(graph: ValidatedDefinition, run: _Walk) -> Iterator[Issue]:
    """Blames the first node that a second token enters, because that is where the join is missing.
    Branches that never meet are blamed on the end event reached second."""
    ends = _ends(graph, run)
    if len(ends) < 2:
        return
    entered: set[str] = set()
    for node_id in run.entered:
        if node_id in entered and not isinstance(graph.nodes[node_id], ParallelGateway):
            culprit = node_id
            break
        entered.add(node_id)
    else:
        culprit = ends[1]
    yield Issue(
        code=IssueCode.PARALLEL_EXTRA_TOKEN,
        element_id=culprit,
        message=f"Parallel branches reach '{culprit}' without being joined, so the process ends "
        f"more than once, {_when(run)}.",
        hint=f"Join the branches with a parallelGateway before '{culprit}'.",
    )
