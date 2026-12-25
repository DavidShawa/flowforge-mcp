"""A definition in words: one readable line per form field and per flow."""

import json
from collections import Counter
from collections.abc import Mapping

from flowforge.core.definition import (
    Applicant,
    ApplicantManager,
    Condition,
    ExclusiveGateway,
    FormField,
    Node,
    ParallelGateway,
    ProcessDefinition,
    RecipientRule,
    RoleRule,
    Scalar,
    SendTask,
    UserRule,
    UserTask,
)
from flowforge.core.text import is_readable

OPERATOR_SIGNS: Mapping[str, str] = {
    "eq": "=",
    "ne": "!=",
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
    "in": "in",
}

NODE_KINDS: Mapping[str, str] = {
    "startEvent": "start",
    "userTask": "approval",
    "sendTask": "notification",
    "exclusiveGateway": "choice",
    "endEvent": "end",
}


def describe(definition: ProcessDefinition) -> list[str]:
    """All that a reader has to compare to see what changed between two versions."""
    name = f"process {literal(definition.name)}"
    return [
        name,
        *form_lines(definition),
        *outline(definition),
        resubmission_rule(definition),
    ]


def resubmission_rule(definition: ProcessDefinition) -> str:
    """Whether the approvals start again when a rejected request comes back."""
    if definition.resubmission == "continue":
        return (
            "A resubmitted request continues where it was rejected, whatever was changed on its "
            "form. Approvals already given stay valid, and the path already taken is not chosen "
            "again."
        )
    if not definition.routing_fields:
        return (
            "A resubmitted request continues where it was rejected, because no condition reads "
            "its form. Approvals already given stay valid."
        )
    return (
        f"If a resubmission changes {' or '.join(map(literal, definition.routing_fields))}, the "
        "request starts again from the beginning on the path that its new values choose, which may "
        "not have the same steps. Every approval on the new path is asked again, and no earlier "
        "one counts. Otherwise it continues where it was rejected, and approvals already given "
        "stay valid."
    )


def form_lines(definition: ProcessDefinition) -> list[str]:
    return [_field_line(field) for field in definition.form_fields]


def _field_line(field: FormField) -> str:
    line = f"field {literal(field.name)}: {field.type}"
    line += ", required" if field.required else ", optional"
    if field.min is not None:
        line += f", at least {literal(field.min)}"
    if field.options:
        line += f", one of {', '.join(map(literal, field.options))}"
    return line


def outline(definition: ProcessDefinition) -> list[str]:
    """Drafts are outlined too, so a flow may name a node that does not exist.

    What an author typed is always in quotes, so no name can pass for another part of a line.
    """
    nodes = {node.id: node for node in definition.nodes}
    name_counts = Counter(node.name for node in definition.nodes)
    incoming = Counter(flow.target for flow in definition.flows)
    outgoing = Counter(flow.source for flow in definition.flows)
    conditions = Counter(flow.source for flow in definition.flows if flow.condition)

    def is_fork(node: Node | None) -> bool:
        return isinstance(node, ParallelGateway) and outgoing[node.id] > 1

    def is_join(node: Node | None) -> bool:
        return isinstance(node, ParallelGateway) and incoming[node.id] > 1

    def label(node_id: str) -> str:
        node = nodes.get(node_id)
        if node is None:
            return f"missing node {literal(node_id)}"
        kind = NODE_KINDS.get(node.type, "parallel gateway")
        if is_fork(node) != is_join(node):
            kind = "fork" if is_fork(node) else "join"
        line = f"{kind} {literal(node.name)}"
        return line if name_counts[node.name] == 1 else f"{line} (id {literal(node.id)})"

    lines = []
    condition_no: Counter[str] = Counter()
    for flow in definition.flows:
        source, target = nodes.get(flow.source), nodes.get(flow.target)
        line = f"{label(flow.source)} -> {label(flow.target)}"
        match target:
            case UserTask(assignee=rule, completion="all"):
                line += f" (approver: {_who(rule)}, everyone has to approve)"
            case UserTask(assignee=rule):
                line += f" (approver: {_who(rule)})"
            case SendTask(recipients=rule):
                line += f" (notifies: {_who(rule)})"
            case ParallelGateway() if is_join(target):
                line += " (waits for all branches)"
            case ExclusiveGateway() if conditions[target.id] > 1:
                line += " (takes the first condition that holds)"
        if flow.condition:
            condition_no[flow.source] += 1
            only_one = conditions[flow.source] == 1
            prefix = "if" if only_one else f"condition {condition_no[flow.source]}:"
            line += f" [{prefix} {condition_text(flow.condition)}]"
        if isinstance(source, ExclusiveGateway) and source.default_flow == flow.id:
            line += " [default]"
        if is_fork(source):
            line += " [in parallel]"
        lines.append(line)
    return lines


def _who(rule: RecipientRule) -> str:
    match rule:
        case Applicant():
            return "applicant"
        case ApplicantManager():
            return "applicant's manager"
        case RoleRule(role=role):
            return f"role {literal(role)}"
        case UserRule(user_id=user_id):
            return f"user {literal(user_id)}"


def condition_text(condition: Condition) -> str:
    sign = OPERATOR_SIGNS[condition.op]
    return f"{literal(condition.field)} {sign} {literal(condition.value)}"


def literal(value: Scalar | list[Scalar]) -> str:
    """The value as JSON on one line, with every character that a reader cannot see escaped.

    JSON keeps the text "5000" apart from the number 5000, and a line break from a typed \\n.
    """
    return "".join(
        c if is_readable(c) else json.dumps(c)[1:-1] for c in json.dumps(value, ensure_ascii=False)
    )
