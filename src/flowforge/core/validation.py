import reprlib
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from itertools import chain

from pydantic import BaseModel

from flowforge.core.definition import (
    ApplicantManager,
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


@dataclass(frozen=True)
class Run:
    """One walk through the process with every exclusive gateway fixed to one branch."""

    choices: tuple[SequenceFlow, ...]  # in the order the gateways were reached
    entered: tuple[str, ...]  # node ids, once per token that entered
    waiting: tuple[Token, ...]  # left at joins when nothing else can move
    moves: int


def validate(defn: ProcessDefinition, directory: Directory) -> ValidatedDefinition | list[Issue]:
    """Each tier assumes the one before it holds, so one mistake is not reported many times."""
    if broken := [*_duplicate_ids(defn), *_dangling_flows(defn)]:
        return broken

    graph = ValidatedDefinition(defn)
    issues = [
        *_event_counts(defn),
        *_unconnected_nodes(graph),
        *_flow_counts(graph),
        *_cycles(graph),
        *_mixed_parallel_gateways(graph),
    ]
    if not issues:
        issues += _pairing(graph)
    issues += [
        *_default_flows(graph),
        *_unexpected_conditions(graph),
        *_condition_operands(defn),
        *_people(defn, directory),
    ]
    return issues or graph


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
        values = condition.value if isinstance(condition.value, list) else [condition.value]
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


def _pairing(graph: ValidatedDefinition) -> Iterator[Issue]:
    """Walk every combination of exclusive branches. Gateways count as independent even when they
    test the same field, so a combination no form can produce is still checked."""
    if not any(isinstance(node, ParallelGateway) for node in graph.nodes.values()):
        return
    graph = _with_stops_at_send_tasks(graph)
    seen: set[tuple[IssueCode, str | None]] = set()
    unexplored: list[tuple[SequenceFlow, ...]] = [()]
    moves = 0
    while unexplored and moves < MAX_MOVES:
        prefix = unexplored.pop()
        run = _walk(graph, prefix)
        moves += run.moves
        for i in range(len(prefix), len(run.choices)):
            siblings = graph.outgoing[run.choices[i].source][1:]
            unexplored += [(*run.choices[:i], other) for other in siblings]
        for issue in chain(_starved_joins(graph, run), _extra_tokens(graph, run)):
            if (issue.code, issue.element_id) not in seen:
                seen.add((issue.code, issue.element_id))
                yield issue
    if unexplored:
        yield Issue(
            code=IssueCode.TOO_MANY_PATHS,
            element_id=None,
            message="The exclusive gateways combine into too many paths to check on each that "
            "forks and joins pair up.",
            hint="Use fewer exclusive gateways, or split the process in two.",
        )


def _with_stops_at_send_tasks(graph: ValidatedDefinition) -> ValidatedDefinition:
    """Tokens pass send tasks inside one `advance()` call. With unjoined forks in a row they double
    at each one, so stop them there, where `_walk` can cap them. It never looks at who approves."""
    anyone = ApplicantManager(kind="applicant_manager")
    nodes = [
        UserTask(type="userTask", id=node.id, name=node.name, assignee=anyone)
        if isinstance(node, SendTask)
        else node
        for node in graph.definition.nodes
    ]
    return ValidatedDefinition(graph.definition.model_copy(update={"nodes": nodes}))


def _walk(graph: ValidatedDefinition, prefix: tuple[SequenceFlow, ...]) -> Run:
    """Follow `prefix`, then the first branch of every gateway reached after it."""
    start = next(n.id for n in graph.nodes.values() if isinstance(n, StartEvent))
    end = next(n.id for n in graph.nodes.values() if isinstance(n, EndEvent))
    choices = {flow.source: flow for flow in prefix}
    visits: Counter[str] = Counter()
    entered: list[str] = []

    def has_room(node_id: str) -> bool:
        visits[node_id] += 1
        return visits[node_id] <= MAX_VISITS_PER_NODE

    def decide(gateway: ExclusiveGateway, _: Token) -> SequenceFlow:
        chosen = choices.setdefault(gateway.id, graph.outgoing[gateway.id][0])
        if has_room(gateway.id):
            return chosen
        # advance() cannot be stopped midway, so take the surplus token out through an end event.
        return SequenceFlow(id="surplus", source=gateway.id, target=end)

    tokens: tuple[Token, ...] = (Token(TokenId("K0"), start, None),)
    released: frozenset[TokenId] = frozenset()
    next_seq = 1
    moves = 0
    while True:
        step = advance(graph, tokens, decide, next_seq, released)
        next_seq = step.next_seq
        moves += len(tokens) + len(step.events)
        entered += [event.target for event in step.events if isinstance(event, FlowTaken)]
        at_tasks = [t for t in step.tokens if isinstance(graph.nodes[t.node_id], UserTask)]
        at_joins = tuple(t for t in step.tokens if not isinstance(graph.nodes[t.node_id], UserTask))
        if not at_tasks:
            return Run(tuple(choices.values()), tuple(entered), at_joins, moves)
        leaving = tuple(t for t in at_tasks if has_room(t.node_id))
        released = frozenset(t.id for t in leaving)
        tokens = at_joins + leaving


def _when(run: Run) -> str:
    taken = listed(f"{flow.source} takes {flow.id}" for flow in run.choices)
    return f"when {taken}" if run.choices else "every time"


def _starved_joins(graph: ValidatedDefinition, run: Run) -> Iterator[Issue]:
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


def _extra_tokens(graph: ValidatedDefinition, run: Run) -> Iterator[Issue]:
    """Blames the first node that a second token enters, because that is where the join is missing.
    Branches that never meet are blamed on the end event reached second."""
    ends = [node_id for node_id in run.entered if isinstance(graph.nodes[node_id], EndEvent)]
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
