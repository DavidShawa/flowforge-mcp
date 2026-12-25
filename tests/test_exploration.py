"""What `explore()` reports, and that the paths it leaves out are only those no request can take."""

import itertools
import random
import time
from collections import Counter
from typing import Any

import pytest

from flowforge.core.definition import (
    ExclusiveGateway,
    ProcessDefinition,
    Scalar,
    ValidatedDefinition,
    parse_definition,
)
from flowforge.core.directory import Department, DepartmentId, Directory, Role, User, UserId
from flowforge.core.engine import apply, start
from flowforge.core.state import (
    Approve,
    Event,
    FlowTaken,
    InstanceId,
    InstanceRerouted,
    InstanceState,
    Reject,
    Resubmit,
)
from flowforge.core.validation import (
    MAX_MOVES,
    MAX_REPORTED_RUNS,
    ExplorationReport,
    Level,
    explore,
    validate,
)
from flowforge.examples import load_example

Raw = dict[str, Any]
Form = dict[str, Scalar]
Path = tuple[frozenset[str], frozenset[tuple[str, int]], bool]

SEEDS = 1000
OPERATIONS = DepartmentId("operations")
OLIVIA = User(UserId("olivia"), "Olivia Park", OPERATIONS, frozenset({Role.EMPLOYEE}))
IVAN = User(UserId("ivan"), "Ivan Brandt", OPERATIONS, frozenset({Role.IT}))
DIRECTORY = Directory(
    users={OLIVIA.id: OLIVIA, IVAN.id: IVAN},
    departments={OPERATIONS: Department(OPERATIONS, "Operations", IVAN.id)},
)

# For every field: its definition, the operators, the values that conditions use, and values that
# lie on, between and beside them. Between two neighbours there is always a form value.
FIELDS: dict[str, tuple[Raw, list[str], list[Any], list[Any]]] = {
    "amount": (
        {"type": "number", "min": 1},
        ["eq", "ne", "gt", "gte", "lt", "lte", "in"],
        [0, 1, 2, 3.0, 4],
        [1, 1.5, 2, 2.5, 3, 3.5, 4, 5],
    ),
    "due": (
        {"type": "date"},
        ["eq", "ne", "gt", "gte", "lt", "lte", "in"],
        ["2027-01-10", "2027-01-20"],
        ["2027-01-05", "2027-01-10", "2027-01-15", "2027-01-20", "2027-01-25"],
    ),
    "kind": (
        {"type": "enum", "options": ["new", "used", "loan"]},
        ["eq", "ne", "in"],
        ["new", "used", "loan"],
        ["new", "used", "loan"],
    ),
    "urgent": ({"type": "boolean"}, ["eq", "ne"], [True, False], [True, False]),
    "site": ({"type": "string"}, ["eq", "ne", "in"], ["north", "south"], ["north", "south", "x"]),
}


class Maker:
    """Makes a process of nested branches, and sometimes sends one flow astray."""

    def __init__(self, rng: random.Random, tasks: bool) -> None:
        self.rng = rng
        self.steps = ["userTask", "sendTask"] if tasks else ["sendTask"]
        self.fields = rng.sample(sorted(FIELDS), 2)
        self.nodes: list[Raw] = []
        self.flows: list[Raw] = []

    def make(self) -> Raw:
        begin = self.node("startEvent")
        last = self.sequence(begin, 0)
        self.flow(last, self.node("endEvent"))
        if self.rng.random() < 0.5:
            stray = self.rng.choice(self.flows)
            stray["target"] = self.rng.choice(self.nodes[1:])["id"]
        fields = [{"name": name, **FIELDS[name][0]} for name in self.fields]
        return {
            "key": "made",
            "name": "Made",
            "form_fields": fields,
            "nodes": self.nodes,
            "flows": self.flows,
        }

    def node(self, kind: str) -> str:
        raw: Raw = {"type": kind, "id": f"n{len(self.nodes)}", "name": kind}
        if kind == "userTask":
            raw["assignee"] = {"kind": "role", "role": "it"}
        if kind == "sendTask":
            raw["recipients"] = {"kind": "applicant"}
        if kind == "exclusiveGateway":
            raw["default_flow"] = ""
        self.nodes.append(raw)
        return str(raw["id"])

    def flow(self, source: str, target: str) -> Raw:
        raw = {"id": f"f{len(self.flows)}", "source": source, "target": target}
        self.flows.append(raw)
        return raw

    def condition(self) -> Raw:
        name = self.rng.choice(self.fields)
        _, operators, values, _ = FIELDS[name]
        op = self.rng.choice(operators)
        some = self.rng.sample(values, self.rng.randint(0, 2))
        return {"field": name, "op": op, "value": some if op == "in" else self.rng.choice(values)}

    def sequence(self, before: str, depth: int) -> str:
        for _ in range(self.rng.randint(1, 3)):
            kinds = ["step", "choice", "fork"] if depth < 2 else ["step"]
            kind = self.rng.choice(kinds)
            if kind == "step":
                step = self.node(self.rng.choice(self.steps))
                self.flow(before, step)
                before = step
            else:
                before = self.split(before, kind, depth)
        return before

    def split(self, before: str, kind: str, depth: int) -> str:
        gateway = "exclusiveGateway" if kind == "choice" else "parallelGateway"
        opening = self.node(gateway)
        self.flow(before, opening)
        closing = self.node(self.rng.choice(self.steps) if kind == "choice" else gateway)
        ways = [self.way(opening, closing, depth) for _ in range(self.rng.randint(2, 3))]
        if kind == "choice":
            default = self.rng.choice(ways)
            next(n for n in self.nodes if n["id"] == opening)["default_flow"] = default["id"]
            for way in ways:
                if way is not default:
                    way["condition"] = self.condition()
        return closing

    def way(self, opening: str, closing: str, depth: int) -> Raw:
        if self.rng.random() < 0.3:
            return self.flow(opening, closing)
        first = len(self.flows)
        self.flow(self.sequence(opening, depth + 1), closing)
        return self.flows[first]


def made(
    seed: int, tasks: bool, resubmission: str = "continue"
) -> tuple[ProcessDefinition, ExplorationReport, random.Random]:
    """The first process of this seed whose graph is sound and whose runs are all in the report."""
    rng = random.Random(seed)
    while True:
        defn = parse_definition(Maker(rng, tasks).make() | {"resubmission": resubmission})
        report = explore(defn, DIRECTORY)
        references, graph, _, rules = report.levels
        assert references.outcome == rules.outcome == "passed", rules.issues
        if graph.outcome == "passed" and report.runs_explored <= MAX_REPORTED_RUNS:
            assert report.all_explored
            return defn, report, rng


def explored_paths(report: ExplorationReport) -> set[Path]:
    return {
        (
            frozenset(choice.flow for choice in run.choices),
            frozenset(Counter(run.entered).items()),
            run.outcome == "starved",
        )
        for run in report.runs
    }


def taken_path(graph: ValidatedDefinition, state: InstanceState, events: list[Event]) -> Path:
    taken = [event for event in events if isinstance(event, FlowTaken)]
    choices = [
        flow.flow_id for flow in taken if isinstance(graph.nodes[flow.source], ExclusiveGateway)
    ]
    entered = Counter(flow.target for flow in taken)
    return frozenset(choices), frozenset(entered.items()), state.status != "completed"


def request_to_the_end(
    graph: ValidatedDefinition, forms: list[Form], rng: random.Random, returns: int
) -> tuple[InstanceState, list[Event]]:
    """Decide tasks in any order until none is left. Up to `returns` times, one is rejected and
    the request comes back with another form."""
    state, first = start(graph, DIRECTORY, InstanceId("R1"), OLIVIA.id, rng.choice(forms))
    events = list(first)
    while pending := [task for task in state.tasks if task.status == "pending"]:
        task = rng.choice(pending)
        if returns and rng.random() < 0.5:
            returns -= 1
            state, _ = apply(graph, DIRECTORY, state, Reject(task.id, IVAN.id, "Fix it."))
            command: Approve | Resubmit = Resubmit(OLIVIA.id, rng.choice(forms))
        else:
            command = Approve(task.id, IVAN.id)
        state, more = apply(graph, DIRECTORY, state, command)
        events += more
    return state, events


def all_forms(defn: ProcessDefinition) -> list[Form]:
    names = [field.name for field in defn.form_fields]
    values = [FIELDS[name][3] for name in names]
    return [dict(zip(names, each, strict=True)) for each in itertools.product(*values)]


def test_every_path_that_a_request_takes_is_explored() -> None:
    returned = left_out = defects = compared = 0
    for seed in range(SEEDS):
        defn, report, rng = made(seed, tasks=True)
        graph = ValidatedDefinition(defn)
        explored = explored_paths(report)
        left_out += report.branches_ruled_out > 0
        for returns in (0, 1, 1, 2, 2, 4):
            state, events = request_to_the_end(graph, all_forms(defn), rng, returns)
            path = taken_path(graph, state, events)
            returned += state.round > 1
            _, entered, stuck = path
            ends = sum(n for name, n in entered if graph.nodes[name].type == "endEvent")
            if stuck or ends > 1:
                defects += 1
                assert report.levels[2].issues, f"seed {seed} hides a defect"
            # A second token at a gateway is a defect already. There the walk may part from it.
            gateways = [n for name, n in entered if graph.nodes[name].type == "exclusiveGateway"]
            if max(gateways, default=0) <= 1:
                compared += 1
                assert path in explored, f"seed {seed} hides {path}"
    # Otherwise the seeds would prove little.
    assert returned > SEEDS and compared > 5 * SEEDS
    assert left_out > SEEDS / 10 and defects > SEEDS / 10


def test_without_approvals_the_explored_paths_are_exactly_those_of_the_forms() -> None:
    for seed in range(SEEDS):
        defn, report, rng = made(seed, tasks=False)
        graph = ValidatedDefinition(defn)
        possible = {
            taken_path(graph, *request_to_the_end(graph, [form], rng, 0))
            for form in all_forms(defn)
        }
        assert explored_paths(report) == possible, f"seed {seed}"


def test_when_a_change_starts_the_path_again_only_the_paths_of_the_forms_are_explored() -> None:
    """With "reroute", an approval opens no other path. The explored ones are exactly those that a
    single form takes, and a request that comes back with other forms ends on one of them."""
    restarted = fewer = compared = 0
    for seed in range(SEEDS):
        defn, report, rng = made(seed, tasks=True, resubmission="reroute")
        graph = ValidatedDefinition(defn)
        forms = all_forms(defn)
        explored = explored_paths(report)
        possible = {taken_path(graph, *request_to_the_end(graph, [form], rng, 0)) for form in forms}
        assert explored == possible, f"seed {seed}"
        fewer += explored < explored_paths(made(seed, tasks=True)[1])
        for returns in (1, 2, 4):
            state, events = request_to_the_end(graph, forms, rng, returns)
            restarts = [i for i, e in enumerate(events) if isinstance(e, InstanceRerouted)]
            restarted += bool(restarts)
            path = taken_path(graph, state, events[restarts[-1] :] if restarts else events)
            compared += 1
            assert path in explored, f"seed {seed} hides {path}"
    assert restarted > SEEDS / 2 and fewer > SEEDS / 20 and compared == 3 * SEEDS


def twins(between: str | None) -> Raw:
    """Two gateways in a row ask whether the cost is above 1,000. The first forks if it is, and the
    second joins if it is. `between` is a node between the two on each branch."""
    raw = load_example("equipment_request")
    costly = {"field": "estimated_cost", "op": "gt", "value": 1000}
    role = {"kind": "role", "role": "it"}

    def node(kind: str, node_id: str, **extra: Any) -> Raw:
        return {"type": kind, "id": node_id, "name": node_id, **extra}

    def flow(source: str, target: str, condition: Raw | None = None) -> Raw:
        return {
            "id": f"{source}>{target}",
            "source": source,
            "target": target,
            "condition": condition,
        }

    raw["nodes"] = [
        node("startEvent", "start"),
        node("parallelGateway", "fork"),
        node("exclusiveGateway", "left", default_flow="left>cheap"),
        node("exclusiveGateway", "right", default_flow="right>cheap"),
        node("parallelGateway", "costly"),
        node("parallelGateway", "cheap"),
        node("endEvent", "end"),
    ]
    raw["flows"] = [
        flow("start", "fork"),
        flow("fork", "left"),
        flow("left", "costly", costly),
        flow("left", "cheap"),
        flow("right", "costly", costly),
        flow("right", "cheap"),
        flow("costly", "end"),
        flow("cheap", "end"),
    ]
    if between is None:
        raw["flows"].append(flow("fork", "right"))
    else:
        rule = {"userTask": {"assignee": role}, "sendTask": {"recipients": role}}[between]
        raw["nodes"].append(node(between, "step", **rule))
        raw["flows"] += [flow("fork", "step"), flow("step", "right")]
    return raw


@pytest.mark.parametrize("between", [None, "sendTask"])
def test_two_gateways_that_ask_the_same_get_the_same_answer(between: str | None) -> None:
    defn = parse_definition(twins(between))
    assert isinstance(validate(defn, DIRECTORY), ValidatedDefinition)
    report = explore(defn, DIRECTORY)
    assert [{choice.flow for choice in run.choices} for run in report.runs] == [
        {"left>costly", "right>costly"},
        {"left>cheap", "right>cheap"},
    ]
    assert report.branches_ruled_out == 2


def test_an_approval_between_them_lets_a_resubmission_change_the_answer() -> None:
    """The first request really gets stuck, so the process has to be refused."""
    defn = parse_definition(twins("userTask"))
    form: Form = {"equipment": "laptop", "estimated_cost": 2000}
    graph = ValidatedDefinition(defn)
    state, _ = start(graph, DIRECTORY, InstanceId("R1"), OLIVIA.id, form)
    [task] = state.tasks
    state, _ = apply(graph, DIRECTORY, state, Reject(task.id, IVAN.id, "Too much."))
    state, _ = apply(graph, DIRECTORY, state, Resubmit(OLIVIA.id, {**form, "estimated_cost": 500}))
    state, _ = apply(graph, DIRECTORY, state, Approve(state.tasks[-1].id, IVAN.id))
    assert state.status == "running"
    assert not [task for task in state.tasks if task.status == "pending"]

    report = explore(defn, DIRECTORY)
    assert {issue.element_id for issue in report.levels[2].issues} == {"cheap", "costly"}
    [stuck] = [
        run
        for run in report.runs
        if [choice.flow for choice in run.choices] == ["left>costly", "right>cheap"]
    ]
    assert (stuck.outcome, stuck.waiting_at) == ("starved", ["costly", "cheap"])


def test_the_same_process_is_sound_when_a_changed_answer_starts_it_again() -> None:
    defn = parse_definition(twins("userTask") | {"resubmission": "reroute"})
    assert isinstance(validate(defn, DIRECTORY), ValidatedDefinition)
    report = explore(defn, DIRECTORY)
    assert (report.runs_explored, report.branches_ruled_out) == (2, 2)


def test_a_report_of_an_example() -> None:
    defn = parse_definition(load_example("supplier_onboarding"))
    report = explore(defn, DIRECTORY)
    assert [(level.name, level.outcome) for level in report.levels] == [
        ("references", "passed"),
        ("graph", "passed"),
        ("pairing", "passed"),
        ("conditions_and_people", "passed"),
    ]
    assert all(level.duration_ms > 0 for level in report.levels)
    assert report.all_explored and report.runs_explored == 2
    assert 0 < report.moves_used < report.max_moves == MAX_MOVES
    with_review = report.runs[0]
    assert with_review.model_dump() == {
        "choices": [{"gateway": "privacy_check", "flow": "personal_data"}],
        "entered": [
            "privacy_check",
            "privacy_review",
            "manager_approval",
            "split",
            "contract_review",
            "account_setup",
            "merge",
            "merge",
            "notify_managers",
            "onboarded",
        ],
        "route": [
            "to_check",
            "personal_data",
            "privacy_done",
            "to_split",
            "to_contract",
            "to_account",
            "contract_done",
            "account_done",
            "to_notify",
            "to_end",
        ],
        "waiting_at": [],
        "ends_reached": 1,
        "outcome": "completed",
    }
    assert ExplorationReport.model_validate_json(report.model_dump_json()) == report


def outcomes(levels: list[Level]) -> list[str]:
    return [level.outcome for level in levels]


def test_a_level_is_skipped_when_an_earlier_one_failed() -> None:
    raw = load_example("equipment_request")
    raw["nodes"].append({"type": "endEvent", "id": "orphan", "name": "Orphan"})
    report = explore(parse_definition(raw), DIRECTORY)
    assert outcomes(report.levels) == ["passed", "failed", "skipped", "passed"]
    assert report.runs == [] and not report.all_explored

    raw["flows"][0]["target"] = "nowhere"
    report = explore(parse_definition(raw), DIRECTORY)
    assert outcomes(report.levels) == ["failed", "skipped", "skipped", "skipped"]


def chain(length: int, forks: bool) -> Raw:
    """Gateways in a row, each with a question of its own, before a fork or a single step."""
    raw = load_example("equipment_request" if forks else "purchase_approval")
    names = [f"g{i}" for i in range(length)]
    raw["form_fields"] += [{"name": name, "type": "boolean"} for name in names]
    entry = raw["flows"][0]
    for name, following in zip(names, [*names[1:], entry["target"]], strict=True):
        if following == entry["target"]:
            step = {"kind": "role", "role": "it"}
            raw["nodes"].append(
                {"type": "userTask", "id": "meet", "name": "Meet", "assignee": step}
            )
            raw["flows"].append({"id": "met", "source": "meet", "target": following})
            following = "meet"
        condition = {"field": name, "op": "eq", "value": True}
        raw["nodes"].append(
            {"type": "exclusiveGateway", "id": name, "name": name, "default_flow": f"{name}_no"}
        )
        raw["flows"] += [
            {"id": f"{name}_no", "source": name, "target": following},
            {"id": f"{name}_yes", "source": name, "target": following, "condition": condition},
        ]
    entry["target"] = names[0]
    return raw


def test_only_the_first_runs_are_in_the_report() -> None:
    report = explore(parse_definition(chain(9, forks=True)), DIRECTORY)
    assert (len(report.runs), report.runs_explored) == (MAX_REPORTED_RUNS, 2**9)
    assert report.all_explored


def test_a_defect_found_after_the_first_runs_is_in_the_report() -> None:
    """The branch of the first gateway that is tried last leads to a fork without a join."""
    raw = chain(9, forks=True)
    raw["nodes"] += [
        {"type": "parallelGateway", "id": "fork", "name": "Fork"},
        {"type": "endEvent", "id": "astray", "name": "Astray"},
    ]
    [last] = [flow for flow in raw["flows"] if flow["id"] == "g0_yes"]
    last["target"] = "fork"
    raw["flows"] += [
        {"id": "back", "source": "fork", "target": "g1"},
        {"id": "away", "source": "fork", "target": "astray"},
    ]
    report = explore(parse_definition(raw), DIRECTORY)
    assert report.runs_explored == 2**9
    assert Counter(run.outcome for run in report.runs) == {
        "completed": MAX_REPORTED_RUNS - 1,
        "ended_twice": 1,
    }
    assert report.runs[-1].outcome == "ended_twice"


def test_a_process_without_forks_is_explored_for_the_report_only() -> None:
    """Its single token always reaches the end, so any number of paths is fine."""
    defn = parse_definition(chain(30, forks=False))
    report = explore(defn, DIRECTORY)
    assert report.levels[2].outcome == "passed"
    assert len(report.runs) == report.runs_explored == MAX_REPORTED_RUNS
    assert not report.all_explored


def test_a_condition_that_is_a_mistake_rules_nothing_out() -> None:
    """Nobody knows yet what its correction will mean."""
    raw = twins(None)
    for flow in raw["flows"]:
        if flow["condition"]:
            flow["condition"]["value"] = "1000"
    report = explore(parse_definition(raw), DIRECTORY)
    assert (report.runs_explored, report.branches_ruled_out) == (4, 0)


def test_gateways_without_a_proper_default_flow_are_explored_too() -> None:
    raw = twins(None)
    for node in raw["nodes"]:
        if node["type"] == "exclusiveGateway":
            node["default_flow"] = "start>fork"
    report = explore(parse_definition(raw), DIRECTORY)
    assert (report.runs_explored, report.branches_ruled_out) == (4, 0)


def test_runs_name_their_choices_in_order() -> None:
    report = explore(parse_definition(chain(3, forks=True)), DIRECTORY)
    assert [choice.gateway for choice in report.runs[0].choices] == ["g0", "g1", "g2"]


def test_long_lists_in_conditions_do_not_make_it_slow() -> None:
    """Behind 11 choices, two gateways with 90 branches each compare a field with 100 values."""
    raw = chain(11, forks=True)
    raw["form_fields"].append({"name": "code", "type": "string"})
    gateways = ["wide", "wider"]
    for name, following in zip(gateways, ["wider", "meet"], strict=True):
        raw["nodes"].append(
            {"type": "exclusiveGateway", "id": name, "name": name, "default_flow": f"{name}_no"}
        )
        raw["flows"].append({"id": f"{name}_no", "source": name, "target": following})
        for i in range(90):
            values = [f"v{i}_{j}" for j in range(100)]
            raw["flows"].append(
                {
                    "id": f"{name}_{i}",
                    "source": name,
                    "target": following,
                    "condition": {"field": "code", "op": "in", "value": values},
                }
            )
    for flow in raw["flows"]:
        if flow["source"] == "g10":
            flow["target"] = "wide"
    started = time.perf_counter()
    report = explore(parse_definition(raw), DIRECTORY)
    assert time.perf_counter() - started < 3
    assert not report.all_explored and report.branches_ruled_out > 1000


def test_a_gateway_that_excludes_thousands_of_values_does_not_make_the_rest_slow() -> None:
    """Its default flow excludes 30,000 values, and 30 gateways after it read the same field. The
    12 choices behind them make it as many walks as the limit allows."""

    def among(name: str) -> Raw:
        return {"field": "code", "op": "in", "value": [f"{name}_{i}" for i in range(100)]}

    questions = {f"g{i}": {"field": f"g{i}", "op": "eq", "value": True} for i in range(12)}
    gateways = [
        ("wide", "meet", [among(f"wide{i}") for i in range(300)]),
        *[(f"h{i}", f"h{i + 1}" if i < 29 else "g0", [among(f"h{i}")]) for i in range(30)],
        *[(f"g{i}", f"g{i + 1}" if i < 11 else "met", [questions[f"g{i}"]]) for i in range(12)],
    ]
    role = {"kind": "role", "role": "it"}
    kinds = {
        "start": "startEvent", "meet": "sendTask", "met": "userTask", "fork": "parallelGateway",
        "task": "userTask", "join": "parallelGateway", "end": "endEvent",
    }  # fmt: skip
    nodes = [
        {"type": kind, "id": id_, "name": id_}
        | {"userTask": {"assignee": role}, "sendTask": {"recipients": role}}.get(kind, {})
        for id_, kind in kinds.items()
    ]
    straight = "start>wide meet>h0 met>fork fork>task fork>join task>join join>end".split()
    flows: list[Raw] = [
        dict(zip(("id", "source", "target"), (id_, *id_.split(">")), strict=True))
        for id_ in straight
    ]
    for name, target, conditions in gateways:
        default = {"id": f"{name}_no", "source": name, "target": target}
        nodes.append(
            {"type": "exclusiveGateway", "id": name, "name": name, "default_flow": default["id"]}
        )
        flows += [
            default,
            *[
                {"id": f"{name}_{i}", "source": name, "target": target, "condition": condition}
                for i, condition in enumerate(conditions)
            ],
        ]
    fields = [{"name": "code", "type": "string"}] + [
        {"name": name, "type": "boolean"} for name in questions
    ]
    raw = {"key": "wide", "name": "Wide", "form_fields": fields, "nodes": nodes, "flows": flows}
    for resubmission in ("continue", "reroute"):
        defn = parse_definition(raw | {"resubmission": resubmission})
        assert (len(defn.nodes), len(defn.flows)) == (50, 392)
        started = time.perf_counter()
        report = explore(defn, DIRECTORY)
        assert time.perf_counter() - started < 3
        assert report.levels[2].issues[0].code == "TOO_MANY_PATHS"
        assert MAX_MOVES <= report.moves_used < MAX_MOVES + 1000  # the last walk is finished
