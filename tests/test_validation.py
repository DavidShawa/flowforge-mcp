import re
import time
from typing import Any

import pytest

from flowforge.core.definition import (
    MAX_CHOICES,
    MAX_FLOWS,
    MAX_FORM_FIELDS,
    MAX_NODES,
    MAX_TEXT_LENGTH,
    ExclusiveGateway,
    SequenceFlow,
    ValidatedDefinition,
    parse_definition,
)
from flowforge.core.directory import Department, DepartmentId, Directory, Role, User, UserId
from flowforge.core.engine import advance
from flowforge.core.state import Token, TokenId
from flowforge.core.validation import IssueCode, validate
from flowforge.examples import load_example

Raw = dict[str, Any]

OPERATIONS = DepartmentId("operations")
OLIVIA = User(UserId("olivia"), "Olivia Park", OPERATIONS, frozenset({Role.EMPLOYEE}))
DIRECTORY = Directory(
    users={OLIVIA.id: OLIVIA},
    departments={OPERATIONS: Department(OPERATIONS, "Operations", OLIVIA.id)},
)


def issues_of(raw: Raw) -> list[tuple[str, str | None]]:
    result = validate(parse_definition(raw), DIRECTORY)
    if isinstance(result, ValidatedDefinition):
        return []
    assert result
    return sorted(((i.code.value, i.element_id) for i in result), key=str)


def element(raw: Raw, element_id: str) -> Raw:
    found: Raw = next(e for e in raw["nodes"] + raw["flows"] if e["id"] == element_id)
    return found


def drop(raw: Raw, *ids: str) -> None:
    for kind in ("nodes", "flows"):
        raw[kind] = [e for e in raw[kind] if e["id"] not in ids]


def node(kind: str, node_id: str, **extra: Any) -> Raw:
    if kind == "userTask":
        extra.setdefault("assignee", {"kind": "role", "role": "it"})
    if kind == "sendTask":
        extra.setdefault("recipients", {"kind": "role", "role": "it"})
    return {"type": kind, "id": node_id, "name": node_id, **extra}


def flow(source: str, target: str, condition: Raw | None = None) -> Raw:
    """The id is `source>target`, so a definition reads as its edges."""
    raw = {"id": f"{source}>{target}", "source": source, "target": target}
    return raw if condition is None else {**raw, "condition": condition}


COSTLY = {"field": "estimated_cost", "op": "gt", "value": 1000}


def with_graph(nodes: list[Raw], flows: list[Raw]) -> Raw:
    """The equipment example with its form and a different graph."""
    return {**load_example("equipment_request"), "nodes": nodes, "flows": flows}


@pytest.fixture
def purchase() -> Raw:
    return load_example("purchase_approval")


@pytest.fixture
def equipment() -> Raw:
    return load_example("equipment_request")


@pytest.mark.parametrize("key", ["purchase_approval", "equipment_request"])
def test_examples_validate(key: str) -> None:
    defn = parse_definition(load_example(key))
    result = validate(defn, DIRECTORY)
    assert isinstance(result, ValidatedDefinition)
    assert result.definition == defn


# Ids and dangling flows


def test_nodes_and_flows_share_one_id_space(purchase: Raw) -> None:
    element(purchase, "to_done")["id"] = "done"
    assert issues_of(purchase) == [("DUPLICATE_ID", "done")]


@pytest.mark.parametrize("end", ["source", "target"])
def test_a_flow_needs_both_ends(purchase: Raw, end: str) -> None:
    element(purchase, "to_done")[end] = "nowhere"
    assert issues_of(purchase) == [("DANGLING_FLOW", "to_done")]


def test_a_flow_cannot_end_at_a_flow(purchase: Raw) -> None:
    element(purchase, "to_check")["target"] = "to_notify"
    assert issues_of(purchase) == [("DANGLING_FLOW", "to_check")]


# Graph rules


def test_no_start_event(purchase: Raw) -> None:
    drop(purchase, "submitted", "to_manager")
    assert issues_of(purchase) == [("START_EVENT_COUNT", None)]


def test_two_start_events(purchase: Raw) -> None:
    purchase["nodes"].append(node("startEvent", "imported"))
    purchase["flows"].append(flow("imported", "manager_approval"))
    assert issues_of(purchase) == [("START_EVENT_COUNT", "imported")]


def test_no_end_event(purchase: Raw) -> None:
    drop(purchase, "done", "to_done")
    assert issues_of(purchase) == [("NO_END_EVENT", None)]


def test_a_definition_without_nodes(purchase: Raw) -> None:
    purchase.update(nodes=[], flows=[])
    assert issues_of(purchase) == [("NO_END_EVENT", None), ("START_EVENT_COUNT", None)]


@pytest.mark.parametrize("kind", ["userTask", "sendTask", "endEvent", "exclusiveGateway"])
def test_a_node_without_incoming_flow_is_only_unreachable(purchase: Raw, kind: str) -> None:
    extra = {"default_flow": "orphan>done"} if kind == "exclusiveGateway" else {}
    purchase["nodes"].append(node(kind, "orphan", **extra))
    if kind != "endEvent":
        purchase["flows"].append(flow("orphan", "done"))
    assert issues_of(purchase) == [("UNREACHABLE_NODE", "orphan")]


@pytest.mark.parametrize("kind", ["userTask", "sendTask", "exclusiveGateway"])
def test_a_node_without_outgoing_flow_is_only_a_dead_end(purchase: Raw, kind: str) -> None:
    extra = {"default_flow": "x"} if kind == "exclusiveGateway" else {}
    purchase["nodes"].append(node(kind, "stuck", **extra))
    purchase["flows"].append(
        {
            **flow("amount_check", "stuck"),
            "condition": {"field": "amount", "op": "gt", "value": 9000},
        }
    )
    assert issues_of(purchase) == [("DEAD_END_NODE", "stuck")]


def test_a_missing_flow_is_reported_at_the_gap_only(purchase: Raw) -> None:
    drop(purchase, "to_check")
    assert issues_of(purchase) == [
        ("DEAD_END_NODE", "manager_approval"),
        ("UNREACHABLE_NODE", "amount_check"),
    ]


@pytest.mark.parametrize(
    ("source", "target", "offender"),
    [
        ("submitted", "finance_review", "submitted"),
        ("manager_approval", "finance_review", "manager_approval"),
        ("notify_office", "archived", "notify_office"),
        ("done", "archived", "done"),
        ("amount_check", "submitted", "submitted"),
    ],
)
def test_flow_counts(purchase: Raw, source: str, target: str, offender: str) -> None:
    if target == "archived":
        purchase["nodes"].append(node("endEvent", "archived"))
    condition = {"field": "amount", "op": "gt", "value": 9000}
    purchase["flows"].append(flow(source, target, condition if source == "amount_check" else None))
    assert issues_of(purchase) == [("INVALID_FLOW_COUNT", offender)]


def test_a_cycle_is_reported_at_the_flow_that_leads_back(purchase: Raw) -> None:
    condition = {"field": "amount", "op": "gt", "value": 9000}
    purchase["flows"].insert(0, flow("amount_check", "manager_approval", condition))
    assert issues_of(purchase) == [("CYCLE", "amount_check>manager_approval")]


def test_every_cycle_is_reported(purchase: Raw) -> None:
    condition = {"field": "amount", "op": "gt", "value": 9000}
    purchase["flows"] += [
        flow("amount_check", "manager_approval", condition),
        flow("amount_check", "amount_check", condition),
        flow("island", "island"),
    ]
    purchase["nodes"].append(node("userTask", "island"))
    assert issues_of(purchase) == [
        ("CYCLE", "amount_check>amount_check"),
        ("CYCLE", "amount_check>manager_approval"),
        ("CYCLE", "island>island"),
    ]


def test_a_process_at_the_size_limit_is_valid() -> None:
    tasks = [f"t{i}" for i in range(MAX_NODES - 2)]
    names = ["start", *tasks, "end"]
    kinds = ["startEvent", *["userTask"] * len(tasks), "endEvent"]
    raw = with_graph(
        [node(kind, name) for kind, name in zip(kinds, names, strict=True)],
        [flow(a, b) for a, b in zip(names, names[1:], strict=False)],
    )
    assert issues_of(raw) == []


@pytest.mark.parametrize("branches", [1, 2])
def test_a_parallel_gateway_is_a_fork_or_a_join(purchase: Raw, branches: int) -> None:
    """`notify_office` has two flows in. One in and one out, or two and two, is neither."""
    purchase["nodes"].append(node("parallelGateway", "gate"))
    purchase["flows"].append(flow("gate", "done"))
    if branches == 1:
        element(purchase, "to_done")["target"] = "gate"
    else:
        purchase["nodes"].append(node("endEvent", "archived"))
        purchase["flows"].append(flow("gate", "archived"))
        element(purchase, "to_notify")["target"] = "gate"
        element(purchase, "to_done")["target"] = "gate"
    assert issues_of(purchase) == [("MIXED_PARALLEL_GATEWAY", "gate")]


# Exclusive gateways and conditions


@pytest.mark.parametrize("default", ["nowhere", "to_done"])
def test_the_default_flow_must_leave_the_gateway(purchase: Raw, default: str) -> None:
    element(purchase, "amount_check")["default_flow"] = default
    assert issues_of(purchase) == [("MISSING_DEFAULT_FLOW", "amount_check")]


def test_a_non_default_branch_needs_a_condition(purchase: Raw) -> None:
    del element(purchase, "to_finance")["condition"]
    assert issues_of(purchase) == [("MISSING_CONDITION", "to_finance")]


@pytest.mark.parametrize("flow_id", ["to_notify", "to_done", "to_manager"])
def test_only_non_default_branches_take_a_condition(purchase: Raw, flow_id: str) -> None:
    condition = {"field": "amount", "op": "lte", "value": 5000}
    element(purchase, flow_id)["condition"] = condition
    assert issues_of(purchase) == [("UNEXPECTED_CONDITION", flow_id)]


def test_a_condition_reads_a_form_field(purchase: Raw) -> None:
    element(purchase, "to_finance")["condition"]["field"] = "total"
    assert issues_of(purchase) == [("UNKNOWN_FIELD", "to_finance")]


def test_a_condition_reads_a_required_field(purchase: Raw) -> None:
    """Otherwise an applicant skips the finance review by leaving `amount` out."""
    purchase["form_fields"][1]["required"] = False
    assert issues_of(purchase) == [("OPTIONAL_CONDITION_FIELD", "to_finance")]


ORDERING = ["gt", "gte", "lt", "lte"]
VALID_VALUE = {
    "string": "laptop",
    "number": 2.5,
    "boolean": False,
    "date": "2028-02-29",
    "enum": "small",
}


def condition_issues(raw: Raw, field_type: str, op: str, value: Any) -> list[Any]:
    options = {"options": ["small", "large"]} if field_type == "enum" else {}
    raw["form_fields"].append({"name": "probe", "type": field_type, **options})
    element(raw, "to_finance")["condition"] = {"field": "probe", "op": op, "value": value}
    return issues_of(raw)


@pytest.mark.parametrize(
    ("field_type", "allowed"),
    [
        ("number", {"eq", "ne", "in", *ORDERING}),
        ("date", {"eq", "ne", "in", *ORDERING}),
        ("string", {"eq", "ne", "in"}),
        ("enum", {"eq", "ne", "in"}),
        ("boolean", {"eq", "ne"}),
    ],
)
@pytest.mark.parametrize("op", ["eq", "ne", "in", *ORDERING])
def test_operators_by_field_type(
    purchase: Raw, field_type: str, allowed: set[str], op: str
) -> None:
    value = VALID_VALUE[field_type]
    found = condition_issues(purchase, field_type, op, [value] if op == "in" else value)
    assert found == ([] if op in allowed else [("OPERATOR_TYPE_MISMATCH", "to_finance")])


@pytest.mark.parametrize(
    ("field_type", "op", "value"),
    [
        ("string", "eq", 5),
        ("number", "eq", "5000"),
        ("number", "eq", True),
        ("number", "in", [1, "2"]),
        ("boolean", "eq", 1),
        ("boolean", "eq", "true"),
        ("date", "eq", "2027-02-29"),
        ("date", "eq", "20270228"),
        ("date", "eq", "2027-02-28T00:00:00"),
        ("date", "eq", 20270228),
        ("enum", "eq", "medium"),
        ("enum", "in", ["small", "medium"]),
    ],
)
def test_a_condition_value_has_the_type_of_its_field(
    purchase: Raw, field_type: str, op: str, value: Any
) -> None:
    found = condition_issues(purchase, field_type, op, value)
    assert found == [("OPERATOR_TYPE_MISMATCH", "to_finance")]


# People


@pytest.mark.parametrize(
    ("node_id", "key"), [("finance_review", "assignee"), ("notify_office", "recipients")]
)
@pytest.mark.parametrize(
    ("rule", "code"),
    [
        ({"kind": "role", "role": "astronaut"}, "UNKNOWN_ROLE"),
        ({"kind": "user", "user_id": "nobody"}, "UNKNOWN_USER"),
        ({"kind": "role", "role": "it"}, None),
        ({"kind": "user", "user_id": "olivia"}, None),
        ({"kind": "applicant_manager"}, None),
    ],
)
def test_assignees_and_recipients_exist(
    purchase: Raw, node_id: str, key: str, rule: Raw, code: str | None
) -> None:
    element(purchase, node_id)[key] = rule
    assert issues_of(purchase) == ([(code, node_id)] if code else [])


def test_a_process_with_a_fork_can_notify_the_applicant(equipment: Raw) -> None:
    drop(equipment, "to_done")
    equipment["nodes"].append(node("sendTask", "tell", recipients={"kind": "applicant"}))
    equipment["flows"] += [flow("merge", "tell"), flow("tell", "done")]
    assert issues_of(equipment) == []


# Several mistakes at once


def test_independent_mistakes_are_reported_together(purchase: Raw) -> None:
    element(purchase, "to_finance")["condition"]["field"] = "total"
    element(purchase, "finance_review")["assignee"]["role"] = "astronaut"
    element(purchase, "notify_office")["recipients"]["user_id"] = "nobody"
    element(purchase, "to_done")["condition"] = {"field": "item", "op": "gt", "value": "a"}
    purchase["nodes"].append(node("userTask", "orphan"))
    purchase["flows"].append(flow("orphan", "done"))
    assert issues_of(purchase) == [
        ("OPERATOR_TYPE_MISMATCH", "to_done"),
        ("UNEXPECTED_CONDITION", "to_done"),
        ("UNKNOWN_FIELD", "to_finance"),
        ("UNKNOWN_ROLE", "finance_review"),
        ("UNKNOWN_USER", "notify_office"),
        ("UNREACHABLE_NODE", "orphan"),
    ]


def test_broken_ids_hide_the_later_tiers(purchase: Raw) -> None:
    element(purchase, "to_done")["target"] = "nowhere"
    purchase["nodes"].append(element(purchase, "finance_review"))
    element(purchase, "notify_office")["recipients"]["user_id"] = "nobody"
    assert issues_of(purchase) == [
        ("DANGLING_FLOW", "to_done"),
        ("DUPLICATE_ID", "finance_review"),
    ]


def test_pairing_is_reported_with_mistakes_outside_the_graph(equipment: Raw) -> None:
    add_a_branch_around_the_join(equipment)
    element(equipment, "it_review")["assignee"]["role"] = "astronaut"
    assert issues_of(equipment) == [
        ("PARALLEL_JOIN_STARVED", "merge"),
        ("UNKNOWN_ROLE", "it_review"),
    ]


def test_pairing_waits_for_a_clean_graph(equipment: Raw) -> None:
    add_a_branch_around_the_join(equipment)
    equipment["nodes"].append(node("endEvent", "orphan"))
    assert issues_of(equipment) == [("UNREACHABLE_NODE", "orphan")]


# Pairing of forks and joins


def add_a_branch_around_the_join(raw: Raw) -> None:
    raw["nodes"].append(node("exclusiveGateway", "cheap", default_flow="cheap>merge"))
    raw["flows"] += [flow("cheap", "merge"), flow("cheap", "done", COSTLY)]
    element(raw, "it_done")["target"] = "cheap"


def test_an_exclusive_branch_that_skips_the_join(equipment: Raw) -> None:
    add_a_branch_around_the_join(equipment)
    result = validate(parse_definition(equipment), DIRECTORY)
    assert isinstance(result, list)
    [issue] = result
    assert (issue.code, issue.element_id) == (IssueCode.PARALLEL_JOIN_STARVED, "merge")
    assert "cheap>done" in issue.message


def test_an_exclusive_choice_inside_a_fork_that_reunites_before_the_join(equipment: Raw) -> None:
    equipment["nodes"] += [
        node("exclusiveGateway", "cheap", default_flow="cheap>recheck"),
        node("sendTask", "notify"),
        node("userTask", "recheck"),
    ]
    equipment["flows"] += [
        flow("cheap", "recheck"),
        flow("cheap", "notify", COSTLY),
        flow("notify", "recheck"),
        flow("recheck", "merge"),
    ]
    element(equipment, "it_done")["target"] = "cheap"
    assert issues_of(equipment) == []


@pytest.mark.parametrize("stop", ["userTask", "sendTask", "endEvent"])
def test_unjoined_branches_are_reported_where_they_meet(stop: str) -> None:
    raw = with_graph(
        [
            node("startEvent", "start"),
            node("parallelGateway", "fork"),
            node("userTask", "a"),
            node("userTask", "b"),
            node(stop, "meet"),
            *([] if stop == "endEvent" else [node("endEvent", "end")]),
        ],
        [
            flow("start", "fork"),
            flow("fork", "a"),
            flow("fork", "b"),
            flow("a", "meet"),
            flow("b", "meet"),
            *([] if stop == "endEvent" else [flow("meet", "end")]),
        ],
    )
    assert issues_of(raw) == [("PARALLEL_EXTRA_TOKEN", "meet")]


def test_branches_that_never_meet_are_reported_at_the_second_end_event() -> None:
    raw = with_graph(
        [
            node("startEvent", "start"),
            node("parallelGateway", "fork"),
            node("endEvent", "first"),
            node("userTask", "slow"),
            node("endEvent", "second"),
        ],
        [
            flow("start", "fork"),
            flow("fork", "slow"),
            flow("fork", "first"),
            flow("slow", "second"),
        ],
    )
    assert issues_of(raw) == [("PARALLEL_EXTRA_TOKEN", "second")]


def test_a_branch_entered_twice_starves_the_join_behind_it() -> None:
    raw = with_graph(
        [
            node("startEvent", "start"),
            node("parallelGateway", "fork"),
            node("userTask", "shared"),
            node("userTask", "other"),
            node("userTask", "early"),
            node("parallelGateway", "join"),
            node("endEvent", "end"),
        ],
        [
            flow("start", "fork"),
            flow("fork", "early"),
            flow("fork", "shared"),
            flow("fork", "other"),
            flow("early", "shared"),
            flow("shared", "join"),
            flow("other", "join"),
            flow("join", "end"),
        ],
    )
    assert issues_of(raw) == [("PARALLEL_JOIN_STARVED", "join")]


def nested(inner_target: str) -> Raw:
    """An outer fork with `c` beside an inner fork of `a` and `b`. `b` leads to `inner_target`."""
    return with_graph(
        [
            node("startEvent", "start"),
            node("parallelGateway", "outer_fork"),
            node("parallelGateway", "inner_fork"),
            node("userTask", "a"),
            node("userTask", "b"),
            node("userTask", "c"),
            node("parallelGateway", "inner_join"),
            node("parallelGateway", "outer_join"),
            node("endEvent", "end"),
        ],
        [
            flow("start", "outer_fork"),
            flow("outer_fork", "inner_fork"),
            flow("outer_fork", "c"),
            flow("inner_fork", "a"),
            flow("inner_fork", "b"),
            flow("a", "inner_join"),
            flow("b", inner_target),
            flow("c", "outer_join"),
            flow("inner_join", "outer_join"),
            flow("outer_join", "end"),
        ],
    )


def test_nested_forks_with_their_own_joins() -> None:
    assert issues_of(nested("inner_join")) == []


def test_an_inner_exclusive_branch_that_jumps_to_the_outer_join() -> None:
    raw = nested("pick")
    raw["nodes"].append(node("exclusiveGateway", "pick", default_flow="pick>inner_join"))
    raw["flows"] += [flow("pick", "inner_join"), flow("pick", "outer_join", COSTLY)]
    assert issues_of(raw) == [
        ("PARALLEL_JOIN_STARVED", "inner_join"),
        ("PARALLEL_JOIN_STARVED", "outer_join"),
    ]


# Hints. An agent follows them literally, so each test applies the advice and validates the result.


def hint_for(raw: Raw, code: str, element_id: str) -> str:
    result = validate(parse_definition(raw), DIRECTORY)
    assert isinstance(result, list)
    [hint] = [i.hint for i in result if (i.code.value, i.element_id) == (code, element_id)]
    assert hint
    return hint


def names(hint: str, element_id: str) -> bool:
    return re.search(rf"\b{re.escape(element_id)}\b", hint) is not None


def test_a_missing_default_flow_is_one_without_a_condition(purchase: Raw) -> None:
    element(purchase, "amount_check")["default_flow"] = "nowhere"
    hint = hint_for(purchase, "MISSING_DEFAULT_FLOW", "amount_check")
    assert names(hint, "to_notify") and not names(hint, "to_finance")

    element(purchase, "amount_check")["default_flow"] = "to_notify"
    assert issues_of(purchase) == []


def test_a_missing_default_flow_is_added_when_every_flow_has_a_condition(purchase: Raw) -> None:
    drop(purchase, "to_notify")
    hint = hint_for(purchase, "MISSING_DEFAULT_FLOW", "amount_check")
    assert names(hint, "amount_check") and not names(hint, "to_finance")

    purchase["flows"].append(flow("amount_check", "notify_office"))
    element(purchase, "amount_check")["default_flow"] = "amount_check>notify_office"
    assert issues_of(purchase) == []


def test_a_default_flow_with_a_condition_gives_way_to_another_flow(purchase: Raw) -> None:
    element(purchase, "amount_check")["default_flow"] = "to_finance"
    hint = hint_for(purchase, "UNEXPECTED_CONDITION", "to_finance")
    assert names(hint, "to_notify")

    element(purchase, "amount_check")["default_flow"] = "to_notify"
    assert issues_of(purchase) == []


def test_a_default_flow_with_a_condition_gives_way_to_a_new_flow(purchase: Raw) -> None:
    drop(purchase, "to_notify")
    element(purchase, "amount_check")["default_flow"] = "to_finance"
    assert names(hint_for(purchase, "UNEXPECTED_CONDITION", "to_finance"), "amount_check")

    purchase["flows"].append(flow("amount_check", "notify_office"))
    element(purchase, "amount_check")["default_flow"] = "amount_check>notify_office"
    assert issues_of(purchase) == []


def test_a_condition_behind_a_task_moves_to_a_new_gateway(purchase: Raw) -> None:
    condition = {"field": "amount", "op": "gt", "value": 100}
    element(purchase, "to_manager")["condition"] = condition
    hint = hint_for(purchase, "UNEXPECTED_CONDITION", "to_manager")
    assert names(hint, "submitted") and names(hint, "manager_approval")

    drop(purchase, "to_manager")
    purchase["nodes"].append(node("exclusiveGateway", "small", default_flow="small>done"))
    purchase["flows"] += [
        flow("submitted", "small"),
        flow("small", "manager_approval", condition),
        flow("small", "done"),
    ]
    assert issues_of(purchase) == []


def into_a_fork(kind: str, *flows_in: Raw, **extra: Any) -> Raw:
    """Two branches of `split` enter `gate`, which forks to `x` and `y`."""
    return with_graph(
        [
            node("startEvent", "start"),
            node(kind, "split", **extra),
            node("userTask", "a"),
            node("userTask", "b"),
            node("parallelGateway", "gate"),
            node("userTask", "x"),
            node("userTask", "y"),
            node("parallelGateway", "join"),
            node("endEvent", "end"),
        ],
        [
            flow("start", "split"),
            flow("split", "a"),
            flow("split", "b", COSTLY if kind == "exclusiveGateway" else None),
            *flows_in,
            flow("gate", "x"),
            flow("gate", "y"),
            flow("x", "join"),
            flow("y", "join"),
            flow("join", "end"),
        ],
    )


@pytest.mark.parametrize(
    ("kind", "extra", "meeting"),
    [
        ("parallelGateway", {}, node("parallelGateway", "meet")),
        (
            "exclusiveGateway",
            {"default_flow": "split>a"},
            node("exclusiveGateway", "meet", default_flow="meet>gate"),
        ),
        ("exclusiveGateway", {"default_flow": "split>a"}, node("userTask", "meet")),
    ],
)
def test_branches_that_enter_a_fork_meet_first(kind: str, extra: Raw, meeting: Raw) -> None:
    raw = into_a_fork(kind, flow("a", "gate"), flow("b", "gate"), **extra)
    hint = hint_for(raw, "MIXED_PARALLEL_GATEWAY", "gate")
    assert names(hint, "gate") and names(hint, meeting["type"].replace("userTask", "task"))

    raw = into_a_fork(kind, flow("a", "meet"), flow("b", "meet"), flow("meet", "gate"), **extra)
    raw["nodes"].append(meeting)
    assert issues_of(raw) == []


def test_a_parallel_gateway_that_does_nothing_is_removed(purchase: Raw) -> None:
    purchase["nodes"].append(node("parallelGateway", "gate"))
    purchase["flows"].append(flow("gate", "done"))
    element(purchase, "to_done")["target"] = "gate"
    hint = hint_for(purchase, "MIXED_PARALLEL_GATEWAY", "gate")
    assert all(names(hint, element_id) for element_id in ("gate", "gate>done", "to_done", "done"))

    drop(purchase, "gate", "gate>done")
    element(purchase, "to_done")["target"] = "done"
    assert issues_of(purchase) == []


def test_a_branch_that_skips_the_fork_skips_the_join(equipment: Raw) -> None:
    equipment["nodes"].append(node("exclusiveGateway", "cheap", default_flow="cheap>merge"))
    equipment["flows"] += [flow("cheap", "split", COSTLY), flow("cheap", "merge")]
    element(equipment, "to_split")["target"] = "cheap"
    assert names(hint_for(equipment, "PARALLEL_JOIN_STARVED", "merge"), "done")

    element(equipment, "cheap>merge")["target"] = "done"
    assert issues_of(equipment) == []


def test_a_branch_that_skips_an_inner_fork_meets_its_join_before_the_outer_one() -> None:
    raw = nested("inner_join")
    raw["nodes"].append(node("exclusiveGateway", "pick", default_flow="pick>inner_join"))
    raw["flows"] += [flow("pick", "inner_fork", COSTLY), flow("pick", "inner_join")]
    element(raw, "outer_fork>inner_fork")["target"] = "pick"
    hint = hint_for(raw, "PARALLEL_JOIN_STARVED", "inner_join")
    assert names(hint, "exclusiveGateway") and names(hint, "outer_join")

    raw["nodes"].append(node("exclusiveGateway", "meet", default_flow="meet>outer_join"))
    raw["flows"].append(flow("meet", "outer_join"))
    element(raw, "pick>inner_join")["target"] = "meet"
    element(raw, "inner_join>outer_join")["target"] = "meet"
    assert issues_of(raw) == []


def test_exclusive_branches_that_need_the_join_meet_before_it(equipment: Raw) -> None:
    add_a_branch_around_the_join(equipment)
    hint = hint_for(equipment, "PARALLEL_JOIN_STARVED", "merge")
    assert names(hint, "merge") and names(hint, "exclusiveGateway")

    equipment["nodes"].append(node("exclusiveGateway", "meet", default_flow="meet>merge"))
    equipment["flows"].append(flow("meet", "merge"))
    element(equipment, "cheap>merge")["target"] = "meet"
    element(equipment, "cheap>done")["target"] = "meet"
    assert issues_of(equipment) == []


@pytest.mark.parametrize(("op", "value"), [("gt", 5000), ("gt", "5000"), ("eq", 5000)])
def test_a_field_of_the_wrong_type_can_change_its_type(purchase: Raw, op: str, value: Any) -> None:
    purchase["form_fields"][1] = {"name": "amount", "type": "string"}
    element(purchase, "to_finance")["condition"].update(op=op, value=value)
    result = validate(parse_definition(purchase), DIRECTORY)
    assert isinstance(result, list)
    assert all(names(i.hint or "", "amount") and names(i.hint or "", "number") for i in result)

    purchase["form_fields"][1]["type"] = "number"
    element(purchase, "to_finance")["condition"]["value"] = 5000
    assert issues_of(purchase) == []


def test_a_type_that_cannot_carry_the_operator_is_the_first_thing_to_change(purchase: Raw) -> None:
    """Changing the operator instead is valid too, but then 8,000 USD would skip finance."""
    purchase["form_fields"][1] = {"name": "amountUSD", "type": "string"}
    element(purchase, "to_finance")["condition"]["field"] = "amountUSD"
    result = validate(parse_definition(purchase), DIRECTORY)
    assert isinstance(result, list) and result
    for issue in result:
        assert (issue.hint or "").startswith("Change the type of 'amountUSD' to number")


def exclusive_chain(length: int) -> Raw:
    """Exclusive gateways in a row, each with two branches, in front of the equipment example."""
    raw = load_example("equipment_request")
    names = [f"g{i}" for i in range(length)]
    for name, following in zip(names, [*names[1:], "gathered"], strict=True):
        raw["nodes"] += [
            node("exclusiveGateway", name, default_flow=f"{name}>{following}"),
            node("userTask", f"{name}_extra"),
        ]
        raw["flows"] += [
            flow(name, following),
            flow(name, f"{name}_extra", COSTLY),
            flow(f"{name}_extra", following),
        ]
    raw["nodes"].append(node("userTask", "gathered"))
    raw["flows"].append(flow("gathered", "split"))
    element(raw, "to_split")["target"] = names[0]
    return raw


def test_a_handful_of_exclusive_gateways_is_explored() -> None:
    assert issues_of(exclusive_chain(8)) == []


def test_too_many_combinations_are_refused_quickly() -> None:
    started = time.perf_counter()
    assert issues_of(exclusive_chain(30)) == [("TOO_MANY_PATHS", None)]
    assert time.perf_counter() - started < 10


@pytest.mark.parametrize("meeting", ["userTask", "sendTask", "exclusiveGateway"])
def test_tokens_that_double_at_every_step_do_not_hang(meeting: str) -> None:
    """Forty forks in a row without a join would make 2**40 tokens."""
    nodes = [node("startEvent", "start"), node("endEvent", "end")]
    flows = [flow("start", "f0")]
    for i in range(40):
        following = f"f{i + 1}" if i < 39 else "end"
        extra = {"default_flow": f"m{i}>{following}"} if meeting == "exclusiveGateway" else {}
        nodes += [node("parallelGateway", f"f{i}"), node(meeting, f"m{i}", **extra)]
        flows += [
            flow(f"f{i}", f"m{i}"),
            {**flow(f"f{i}", f"m{i}"), "id": f"again{i}"},
            flow(f"m{i}", following),
        ]
    assert issues_of(with_graph(nodes, flows)) == [("PARALLEL_EXTRA_TOKEN", "m0")]


def test_a_costly_walk_is_cut_short() -> None:
    """Behind nine choices, four tokens enter a fork as wide as the limit allows, and its join
    never completes."""
    names = [*(f"g{i}" for i in range(9)), "ready"]
    nodes = [
        node("startEvent", "start"),
        *(
            node("exclusiveGateway", a, default_flow=f"{a}>{b}")
            for a, b in zip(names, names[1:], strict=False)
        ),
        node("userTask", "ready"),
        node("parallelGateway", "double"),
        node("userTask", "meet"),
        node("parallelGateway", "fork"),
        node("exclusiveGateway", "skip", default_flow="skip>end"),
        node("parallelGateway", "join"),
        node("endEvent", "end"),
    ]
    flows = [
        flow("start", "g0"),
        *(flow(a, b) for a, b in zip(names, names[1:], strict=False)),
        *({**flow(a, b, COSTLY), "id": f"{a}!"} for a, b in zip(names, names[1:], strict=False)),
        flow("ready", "double"),
        *({**flow("double", "meet"), "id": f"again{i}"} for i in range(4)),
        flow("meet", "fork"),
        flow("fork", "skip"),
        flow("skip", "end"),
        flow("skip", "join", COSTLY),
        flow("join", "end"),
    ]
    flows += [{**flow("fork", "join"), "id": f"wide{i}"} for i in range(MAX_FLOWS - len(flows))]
    started = time.perf_counter()
    assert ("TOO_MANY_PATHS", None) in issues_of(with_graph(nodes, flows))
    assert time.perf_counter() - started < 3


@pytest.mark.parametrize("broken", ["unknown_field", "wrong_values", "cycles"])
def test_a_report_does_not_repeat_long_lists(purchase: Raw, broken: str) -> None:
    """Every flow is wrong, and what is wrong with it is as long as the limits allow."""

    def long(name: str) -> str:
        return name.ljust(MAX_TEXT_LENGTH, "x")

    if broken == "cycles":
        names = [long(f"n{i}_") for i in range(MAX_NODES)]
        ahead = [flow(a, b) for a, b in zip(names, names[1:], strict=False)]
        back = [flow(name, names[0]) for name in names]
        raw = with_graph([node("userTask", name) for name in names], [*ahead, *back])
        for i, each in enumerate(raw["flows"]):
            each["id"] = long(f"f{i}_")
    else:
        choices = [long(f"o{i}_") for i in range(MAX_CHOICES)]
        purchase["form_fields"] = [
            {"name": long(f"f{i}_"), "type": "enum", "options": choices}
            for i in range(MAX_FORM_FIELDS)
        ]
        field = "total" if broken == "unknown_field" else purchase["form_fields"][0]["name"]
        condition = {
            "field": field,
            "op": "in",
            "value": [long(f"v{i}_") for i in range(MAX_CHOICES)],
        }
        for i in range(MAX_FLOWS - len(purchase["flows"])):
            extra = {"id": long(f"c{i}_"), "condition": condition}
            purchase["flows"].append({**flow("amount_check", "notify_office"), **extra})
        raw = purchase
    result = validate(parse_definition(raw), DIRECTORY)
    assert isinstance(result, list)
    assert len(result) >= MAX_NODES
    assert max(len(issue.model_dump_json()) for issue in result) < 3_000


def test_gateways_that_test_the_same_field_are_treated_as_independent() -> None:
    """Known to be too strict. Both gateways ask the same question, so real data always sends both
    branches to the same join, yet the mixed combinations are checked and refused."""
    raw = with_graph(
        [
            node("startEvent", "start"),
            node("parallelGateway", "fork"),
            node("exclusiveGateway", "it_cost", default_flow="it_cost>cheap"),
            node("exclusiveGateway", "finance_cost", default_flow="finance_cost>cheap"),
            node("parallelGateway", "costly"),
            node("parallelGateway", "cheap"),
            node("endEvent", "end"),
        ],
        [
            flow("start", "fork"),
            flow("fork", "it_cost"),
            flow("fork", "finance_cost"),
            flow("it_cost", "costly", COSTLY),
            flow("it_cost", "cheap"),
            flow("finance_cost", "costly", COSTLY),
            flow("finance_cost", "cheap"),
            flow("costly", "end"),
            flow("cheap", "end"),
        ],
    )
    assert issues_of(raw) == [
        ("PARALLEL_JOIN_STARVED", "cheap"),
        ("PARALLEL_JOIN_STARVED", "costly"),
    ]

    graph = ValidatedDefinition(parse_definition(raw))
    for is_costly in (True, False):

        def decide(gateway: ExclusiveGateway, _: Token, costly: bool = is_costly) -> SequenceFlow:
            return next(
                f for f in graph.outgoing[gateway.id] if (f.condition is not None) == costly
            )

        assert advance(graph, (Token(TokenId("K0"), "start", None),), decide, 1).tokens == ()
