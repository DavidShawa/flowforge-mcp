"""A resubmission on a process that starts again when a value that decides the path has changed."""

from collections import Counter
from itertools import combinations
from typing import Any

import pytest
from definitions import PURCHASE, purchase
from office import Office
from test_engine import (
    ALICE,
    DIRECTORY,
    FELIX,
    FIONA,
    IVAN,
    MARK,
    definition,
    flows,
    people,
    refusal,
)
from test_exploration import DIRECTORY as SMALL
from test_exploration import IVAN as APPROVER
from test_exploration import OLIVIA, SEEDS, Form, all_forms, made
from test_replay import results
from test_web import board

from flowforge.__main__ import find_principal
from flowforge.core.definition import ProcessDefinition, ValidatedDefinition, parse_definition
from flowforge.core.describe import resubmission_rule
from flowforge.core.directory import UserId
from flowforge.core.engine import apply, handovers_of, rest_of_path, standing_tasks, start
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.state import (
    Approve,
    Handover,
    InstanceCompleted,
    InstanceId,
    InstanceRerouted,
    InstanceResubmitted,
    InstanceState,
    Reject,
    Resubmit,
    Task,
    TaskCreated,
    Transfer,
)
from flowforge.core.validation import validate
from flowforge.examples import load_example
from flowforge.prompts import EXPLAIN
from flowforge.tools import get_comment_context, get_instance, reject_request
from flowforge.usecases.authoring import _sha256
from flowforge.usecases.resources import get_timeline

REROUTE = {"resubmission": "reroute"}
CONTINUE = {"resubmission": "continue"}
BUYING = definition(purchase() | REROUTE)
SIGNING = definition(purchase(countersigned=True) | REROUTE)
SUPPLIER = load_example("supplier_onboarding")
ONBOARDING = definition(SUPPLIER | REROUTE)
OLIVIA_IS_TOLD = {"kind": "user", "user_id": "olivia"}
PRIVACY = {"supplier": "Bluefen Optics", "category": "goods", "annual_spend": 900}


def desk(amount: float, item: str = "desk") -> Form:
    return {"item": item, "amount": amount}


def supplier(personal: bool) -> Form:
    return {**PRIVACY, "handles_personal_data": personal}


def begin(defn: ValidatedDefinition, form: Form) -> InstanceState:
    return start(defn, DIRECTORY, InstanceId("R-1"), ALICE, form)[0]


def waiting(state: InstanceState) -> list[tuple[str, list[UserId]]]:
    """Every task that waits: its step, and who can decide it."""
    return [(t.node_id, sorted(t.candidates)) for t in state.tasks if t.status == "pending"]


def task_at(state: InstanceState, node_id: str, actor: UserId) -> Task:
    [task] = [
        t
        for t in state.tasks
        if (t.node_id, t.status) == (node_id, "pending") and actor in t.candidates
    ]
    return task


def approve(
    defn: ValidatedDefinition, state: InstanceState, *decisions: tuple[str, UserId]
) -> InstanceState:
    for node_id, actor in decisions:
        command = Approve(task_at(state, node_id, actor).id, actor)
        state, _ = apply(defn, DIRECTORY, state, command)
    return state


def reject(
    defn: ValidatedDefinition, state: InstanceState, node_id: str, actor: UserId
) -> InstanceState:
    command = Reject(task_at(state, node_id, actor).id, actor, "Too much")
    return apply(defn, DIRECTORY, state, command)[0]


def resubmit(defn: ValidatedDefinition, state: InstanceState, form: Form) -> InstanceState:
    return apply(defn, DIRECTORY, state, Resubmit(ALICE, form))[0]


BY_MARK = ("manager_approval", MARK)
AT_FINANCE = ("finance_review", [FELIX, FIONA])
AT_MARK = ("manager_approval", [MARK])


# --- The setting ---


@pytest.mark.parametrize(
    ("key", "sha256"),
    [
        ("purchase_approval", "76a84ea08c994d904a29d45134ebbf5b9e19eb668fcb3bbbeb7b261227a22bab"),
        ("equipment_request", "6b507c57f6cf9576636439fbb2ba9a7a304f60c45984d8d1e04a4be86a9ce48b"),
    ],
)
def test_a_definition_from_before_the_setting_keeps_its_hash_and_its_stored_form(
    key: str, sha256: str
) -> None:
    """The hashes are those of the code before the setting existed."""
    raw = load_example(key)
    for same in (raw, raw | CONTINUE):
        parsed = definition(same).definition
        assert parsed.resubmission == "continue"
        assert _sha256(parsed) == sha256
        assert "resubmission" not in parsed.model_dump(mode="json")
    rerouted = definition(raw | REROUTE).definition
    assert rerouted.model_dump(mode="json")["resubmission"] == "reroute"
    assert _sha256(rerouted) != sha256


# --- A value that decides the path has changed ---


def test_a_lower_amount_is_looked_at_again_although_it_no_longer_needs_finance() -> None:
    """Without the setting, 500 goes back to finance alone. The manager who approved 20,000 never
    sees it."""
    state = approve(BUYING, begin(BUYING, desk(20_000)), BY_MARK)
    returned = reject(BUYING, state, "finance_review", FIONA)

    again, events = apply(BUYING, DIRECTORY, returned, Resubmit(ALICE, desk(500)))
    [token] = again.tokens
    [asked] = [task for task in again.tasks if task.status == "pending"]
    assert events[:2] == (
        InstanceResubmitted(2, desk(20_000), desk(500)),
        InstanceRerouted(frozenset({"amount"})),
    )
    assert flows(events) == ["to_manager"]
    assert events[-1] == TaskCreated(asked.id, "manager_approval", frozenset({MARK}))
    assert (again.status, again.round, again.path_from_round) == ("running", 2, 2)
    assert token.node_id == "manager_approval"
    assert token.id not in {t.token_id for t in returned.tasks} | {t.id for t in returned.tokens}
    assert waiting(again) == [AT_MARK]
    assert standing_tasks(again, "finance_review") == []

    done = approve(BUYING, again, BY_MARK)
    assert done.status == "completed"
    assert [t.node_id for t in done.tasks if t.round == 2] == ["manager_approval"]


def test_a_higher_amount_gets_the_step_that_it_needs() -> None:
    returned = reject(BUYING, begin(BUYING, desk(3000)), *BY_MARK)
    state = approve(BUYING, resubmit(BUYING, returned, desk(8000)), BY_MARK)
    assert waiting(state) == [AT_FINANCE]


def test_a_gateway_that_was_passed_is_decided_again() -> None:
    """The privacy review comes first. Only then does the change on the form make it necessary."""
    for setting, asked in (
        (CONTINUE, [("account_setup", [IVAN]), ("contract_review", [FELIX])]),
        (REROUTE, [("privacy_review", [IVAN])]),
    ):
        defn = definition(SUPPLIER | setting)
        state = approve(defn, begin(defn, supplier(False)), BY_MARK, ("contract_review", FIONA))
        returned = reject(defn, state, "contract_review", FELIX)
        assert sorted(waiting(resubmit(defn, returned, supplier(True)))) == asked


def test_the_same_path_is_asked_again_too_because_the_approvals_were_for_another_value() -> None:
    state = approve(BUYING, begin(BUYING, desk(20_000)), BY_MARK)
    again = resubmit(BUYING, reject(BUYING, state, "finance_review", FIONA), desk(9000))
    assert waiting(again) == [AT_MARK]
    assert waiting(approve(BUYING, again, BY_MARK)) == [AT_FINANCE]


def test_a_rejection_inside_a_parallel_branch_leaves_no_token_at_the_join() -> None:
    """One branch had arrived there. A token left over would complete the join too early."""
    signed = (BY_MARK, ("contract_review", FIONA), ("contract_review", FELIX))
    state = approve(ONBOARDING, begin(ONBOARDING, supplier(False)), *signed)
    assert {token.node_id for token in state.tokens} == {"merge", "account_setup"}

    returned = reject(ONBOARDING, state, "account_setup", IVAN)
    again = resubmit(ONBOARDING, returned, supplier(True))
    assert [token.node_id for token in again.tokens] == ["privacy_review"]

    halfway = approve(ONBOARDING, again, ("privacy_review", IVAN), *signed)
    assert (halfway.status, waiting(halfway)) == ("running", [("account_setup", [IVAN])])
    assert approve(ONBOARDING, halfway, ("account_setup", IVAN)).status == "completed"


def test_a_step_for_everyone_asks_everyone_again_and_each_of_them_once() -> None:
    state = approve(SIGNING, begin(SIGNING, desk(8000)), BY_MARK, ("finance_review", FIONA))
    returned = reject(SIGNING, state, "finance_review", FELIX)

    again = approve(SIGNING, resubmit(SIGNING, returned, desk(7000)), BY_MARK)
    assert waiting(again) == [("finance_review", [FELIX]), ("finance_review", [FIONA])]
    halfway = approve(SIGNING, again, ("finance_review", FELIX))
    assert waiting(halfway) == [("finance_review", [FIONA])]
    assert approve(SIGNING, halfway, ("finance_review", FIONA)).status == "completed"


def test_a_form_that_leads_to_a_step_nobody_can_approve_is_refused_and_can_be_corrected() -> None:
    only_fiona = people(FIONA)
    state, _ = start(BUYING, only_fiona, InstanceId("R-1"), FIONA, desk(3000))
    rejection = Reject(task_at(state, *BY_MARK).id, MARK, "Wrong price")
    returned, _ = apply(BUYING, only_fiona, state, rejection)
    with pytest.raises(DomainError) as caught:
        apply(BUYING, only_fiona, returned, Resubmit(FIONA, desk(8000)))
    assert caught.value.code is ErrorCode.NO_ASSIGNEE
    again, _ = apply(BUYING, only_fiona, returned, Resubmit(FIONA, desk(4000)))
    assert (again.round, again.path_from_round, waiting(again)) == (2, 2, [AT_MARK])


def test_a_new_path_without_any_approval_ends_as_a_new_request_would() -> None:
    raw = purchase() | REROUTE
    ends = {flow["id"]: flow for flow in raw["flows"]}
    ends["to_manager"]["target"], ends["to_check"]["target"] = "amount_check", "notify_office"
    ends["to_finance"]["target"] = "manager_approval"
    raw["nodes"] = [node for node in raw["nodes"] if node["id"] != "finance_review"]
    raw["flows"] = [flow for flow in raw["flows"] if flow["source"] != "finance_review"]
    defn = validate(definition(raw).definition, DIRECTORY)
    assert isinstance(defn, ValidatedDefinition), defn

    returned = reject(defn, begin(defn, desk(8000)), *BY_MARK)
    done, events = apply(defn, DIRECTORY, returned, Resubmit(ALICE, desk(100)))
    assert (done.status, done.tokens) == ("completed", ())
    assert events[-1] == InstanceCompleted()
    assert begin(defn, desk(100)).status == "completed"


# --- Nothing that decides the path has changed ---


@pytest.mark.parametrize("form", [desk(20_000), desk(20_000.0), desk(20_000, item="lamp")])
def test_any_other_change_continues_exactly_as_without_the_setting(form: Form) -> None:
    ends = []
    for setting in (CONTINUE, REROUTE):
        defn = definition(purchase(countersigned=True) | setting)
        state = approve(defn, begin(defn, desk(20_000)), BY_MARK, ("finance_review", FIONA))
        returned = reject(defn, state, "finance_review", FELIX)
        ends.append(apply(defn, DIRECTORY, returned, Resubmit(ALICE, form)))
    assert ends[0] == ends[1]
    assert waiting(ends[0][0]) == [("finance_review", [FELIX])]


def test_a_process_without_conditions_never_starts_again() -> None:
    defn = definition(load_example("equipment_request") | REROUTE)
    state = begin(defn, {"equipment": "laptop", "estimated_cost": 900})
    returned = reject(defn, state, "it_review", IVAN)
    again = resubmit(defn, returned, {"equipment": "phone", "estimated_cost": 90})
    assert (again.round, again.path_from_round, again.tokens) == (2, 1, state.tokens)


# --- Several rounds, and tasks that were handed over ---


def test_a_resubmission_that_continues_keeps_only_the_approvals_since_the_last_start() -> None:
    state = approve(SIGNING, begin(SIGNING, desk(20_000)), BY_MARK, ("finance_review", FIONA))
    state = resubmit(SIGNING, reject(SIGNING, state, "finance_review", FELIX), desk(9000))
    state = approve(SIGNING, state, BY_MARK, ("finance_review", FELIX))
    returned = reject(SIGNING, state, "finance_review", FIONA)

    third = resubmit(SIGNING, returned, desk(9000, item="lamp"))
    assert (third.round, third.path_from_round) == (3, 2)
    assert waiting(third) == [("finance_review", [FIONA])]  # felix approved in round 2
    assert [t.acted_by for t in standing_tasks(third, "finance_review")] == [FELIX, None]
    assert approve(SIGNING, third, ("finance_review", FIONA)).status == "completed"


def test_two_starts_in_a_row_and_back_to_the_first_amount() -> None:
    state = approve(BUYING, begin(BUYING, desk(20_000)), BY_MARK)
    state = resubmit(BUYING, reject(BUYING, state, "finance_review", FIONA), desk(500))
    state = resubmit(BUYING, reject(BUYING, state, *BY_MARK), desk(20_000))
    assert (state.round, state.path_from_round, waiting(state)) == (3, 3, [AT_MARK])
    state = approve(BUYING, state, BY_MARK)
    assert waiting(state) == [AT_FINANCE]  # mark's approval of 20,000 in round 1 is not reused
    assert approve(BUYING, state, ("finance_review", FELIX)).status == "completed"
    assert len({task.id for task in state.tasks}) == len(state.tasks)


def handed_over(state: InstanceState, node_id: str, giver: UserId, to: UserId) -> InstanceState:
    command = Transfer(task_at(state, node_id, giver).id, giver, to)
    return apply(BUYING, DIRECTORY, state, command)[0]


def test_a_handover_ends_with_the_path_it_was_made_on() -> None:
    state = handed_over(begin(BUYING, desk(3000)), *BY_MARK, IVAN)
    state = resubmit(BUYING, reject(BUYING, state, "manager_approval", IVAN), desk(4000))
    assert waiting(state) == [AT_MARK]  # the process names mark, and ivan only stood in for him
    assert state.tasks[-1].handovers == ()

    # Each of the tasks keeps the handover that was made on it, whatever rounds follow.
    state = handed_over(state, *BY_MARK, IVAN)
    state = resubmit(BUYING, reject(BUYING, state, "manager_approval", IVAN), desk(4500))
    own = [handovers_of(state, task).own for task in state.tasks]
    assert own == [(Handover(MARK, IVAN),), (Handover(MARK, IVAN),), ()]
    assert [handovers_of(state, task).inherited for task in state.tasks] == [(), (), ()]


def test_a_handover_is_still_inherited_when_the_request_continues() -> None:
    state = handed_over(begin(BUYING, desk(3000)), *BY_MARK, IVAN)
    returned = reject(BUYING, state, "manager_approval", IVAN)
    state = resubmit(BUYING, returned, desk(3000, item="lamp"))
    assert waiting(state) == [("manager_approval", [IVAN])]
    assert handovers_of(state, state.tasks[-1]).inherited == (Handover(MARK, IVAN),)


def test_whoever_approved_an_earlier_path_can_receive_a_task_on_the_new_one() -> None:
    """Their approval no longer counts, so they do not count twice."""
    state = approve(SIGNING, begin(SIGNING, desk(20_000)), BY_MARK, ("finance_review", FIONA))
    task = task_at(state, "finance_review", FELIX)
    refused = refusal(state, Transfer(task.id, FELIX, FIONA))  # type: ignore[arg-type]
    assert "nobody can approve one step twice" in refused.message

    state = resubmit(SIGNING, reject(SIGNING, state, "finance_review", FELIX), desk(9000))
    state = approve(SIGNING, state, BY_MARK)
    fiona, felix = (task_at(state, "finance_review", user) for user in (FIONA, FELIX))
    state, _ = apply(SIGNING, DIRECTORY, state, Transfer(fiona.id, FIONA, IVAN))
    state, _ = apply(SIGNING, DIRECTORY, state, Transfer(felix.id, FELIX, FIONA))
    assert waiting(state) == [("finance_review", [FIONA]), ("finance_review", [IVAN])]


# --- Any process and any sequence ---


def steps_needed(graph: ValidatedDefinition, form: Form) -> Counter[str]:
    """The approvals that a new request with this form gets."""
    state, events = start(graph, SMALL, InstanceId("new"), OLIVIA.id, form)
    events += rest_of_path(graph, SMALL, state)
    return Counter(event.node_id for event in events if isinstance(event, TaskCreated))


def test_no_request_gets_stuck_or_ends_without_the_approvals_that_its_last_form_needs() -> None:
    restarted = continued = completed = 0
    for seed in range(SEEDS):
        defn, report, rng = made(seed, tasks=True, resubmission="reroute")
        if any(level.issues for level in report.levels):
            continue
        graph = ValidatedDefinition(defn)
        for returns in (1, 2, 4):
            form = rng.choice(all_forms(defn))
            state, _ = start(graph, SMALL, InstanceId("R1"), OLIVIA.id, form)
            seen_by: dict[str, Any] = {}  # by approved task: what it was approved for
            while state.status != "completed":
                pending = [task for task in state.tasks if task.status == "pending"]
                assert pending, f"seed {seed} is stuck"
                for one, other in combinations(pending, 2):
                    assert (one.token_id, one.node_id) != (other.token_id, other.node_id)
                task = rng.choice(pending)
                if not returns or rng.random() < 0.5:
                    seen_by[task.id] = {n: state.form[n] for n in defn.routing_fields}
                    state, _ = apply(graph, SMALL, state, Approve(task.id, APPROVER.id))
                    continue
                returns -= 1
                state, _ = apply(graph, SMALL, state, Reject(task.id, APPROVER.id, "Fix it."))
                before = state.path_from_round
                form = rng.choice([form, *all_forms(defn)][: rng.choice([1, None])])
                state, _ = apply(graph, SMALL, state, Resubmit(OLIVIA.id, form))
                restarted += state.path_from_round != before
                continued += state.path_from_round == before
            completed += 1
            standing = [
                task
                for node_id in graph.nodes
                for task in standing_tasks(state, node_id)
                if task.status == "approved"
            ]
            assert Counter(t.node_id for t in standing) == steps_needed(graph, form), seed
            now = {name: form[name] for name in defn.routing_fields}
            assert all(seen_by[task.id] == now for task in standing), seed
    assert restarted > SEEDS / 2 and continued > SEEDS / 2 and completed > SEEDS


# --- Through the tools ---


@pytest.fixture
def lowered(empty_office: Office) -> Office:
    """REQ-0001 by dana: maya approved 20,000 and fiona rejected it, so it came back with 500."""
    office = empty_office
    office.publish(purchase() | REROUTE)
    office.buy(20_000)
    office.approve("maya", comment="Needed")
    office.reject("fiona", "Too expensive")
    office.resubmit(500)
    return office


def test_the_applicant_learns_before_and_after_whether_the_approvals_start_again(
    empty_office: Office,
) -> None:
    office = empty_office
    office.publish(purchase() | REROUTE)
    rule = office.ok("dana", "get_process", process_key=PURCHASE)["current"]["on_resubmission"]
    assert 'changes "amount"' in rule and "starts again" in rule
    first = office.ok(
        "dana", "start_process_instance",
        process_key=PURCHASE, form={"item": "Oscilloscope", "amount": 20_000},
    )  # fmt: skip
    assert (first["approvals_count_from_round"], first["last_resubmission"]) == (1, None)
    office.approve("maya")
    assert office.reject("fiona", "Too expensive")["returned"]["on_resubmission"] == rule

    same = office.resubmit(20_000, justification="For the lab")
    assert same["approvals_count_from_round"] == 1
    assert same["last_resubmission"].startswith("The approvals did not start again.")
    assert "because no value that decides the path was changed" in same["last_resubmission"]
    assert "Approvals already given stay valid" in same["last_resubmission"]

    office.reject("fiona", "Still too expensive")
    lower = office.resubmit(500)
    assert lower["approvals_count_from_round"] == lower["round"] == 3
    assert lower["last_resubmission"].startswith("The approvals started again in round 3")
    assert 'decides the path: "amount"' in lower["last_resubmission"]
    assert [step["waiting_for"] for step in lower["current_nodes"]] == [["maya"]]
    assert office.show("maya")["last_resubmission"] == lower["last_resubmission"]

    office.reject("maya", "Which one?")
    assert "Approvals given since round 3 stay valid" in office.resubmit(500)["last_resubmission"]


def test_the_description_of_a_rejection_is_true_for_both_settings() -> None:
    """After a restart, the new path may not have the rejected step at all."""
    said = " ".join((reject_request.__doc__ or "").split())
    assert "asked again and approvals already given stay valid, or the request starts again" in said
    assert "which may not have these steps, and no earlier approval counts" in said


def test_every_text_about_a_restart_says_that_only_the_new_path_is_asked() -> None:
    """Otherwise a model tells an applicant that a step that the new path drops is asked again."""
    schema = ProcessDefinition.model_json_schema()["properties"]["resubmission"]["description"]
    assert "every approval on that path is asked again" in schema
    rule = resubmission_rule(parse_definition(purchase() | REROUTE))
    assert "Every approval on the new path is asked again" in rule and "may not have" in rule


def test_every_text_about_the_round_from_which_approvals_count_says_which_way() -> None:
    for text in (get_instance.__doc__, get_comment_context.__doc__, EXPLAIN):
        said = " ".join((text or "").split())
        assert "approvals of this round and later count, earlier ones do not" in said


def test_a_restart_names_only_what_it_knows_about_the_fields_that_decide_the_path(
    empty_office: Office,
) -> None:
    """The request does not know which of several fields has changed. The audit log does."""
    office = empty_office
    raw = purchase() | REROUTE
    names = [f"limit_{number}" for number in range(30)]
    raw["form_fields"] += [{"name": name, "type": "number"} for name in names]
    flows = [flow for flow in raw["flows"] if flow["id"] != "to_finance"]
    [to_finance] = [flow for flow in raw["flows"] if flow["id"] == "to_finance"]
    others = [
        to_finance | {"id": f"by_{name}", "condition": {"field": name, "op": "gt", "value": 5000}}
        for name in names
    ]
    office.publish(raw | {"flows": [*flows, to_finance, *others]})
    limits = dict.fromkeys(names, 1)
    form = {"item": "Oscilloscope", "amount": 20_000} | limits
    office.ok("dana", "start_process_instance", process_key=PURCHASE, form=form)
    office.reject("maya", "Too expensive")

    said = office.resubmit(500, **limits)["last_resubmission"]
    assert "changed at least one of the values that decide the path: " in said
    assert '"amount", "limit_0"' in said and "more. get_audit_log" in said
    assert "limit_29" not in said and len(said) < 700
    [row] = office.ok(
        "maya", "get_audit_log", instance_id="REQ-0001", tool="resubmit_request"
    )["rows"]  # fmt: skip
    assert list(row["detail"]["changes"]) == ["amount"]


def test_a_task_says_when_its_approval_no_longer_counts(lowered: Office) -> None:
    def marked(view: Any) -> list[tuple[int, str, bool | None]]:
        return [
            (task["round"], task["status"], task.get("approval_no_longer_counts"))
            for task in view["tasks"]
        ]

    assert marked(lowered.show("maya")) == [
        (1, "approved", True),
        (1, "rejected", None),
        (2, "pending", None),
    ]
    assert marked(lowered.approve("maya"))[2] == (2, "approved", None)


def test_an_approval_that_still_counts_after_a_resubmission_is_not_marked(office: Office) -> None:
    office.buy(20_000)
    office.approve("maya")
    office.reject("fiona", "Too expensive")
    tasks = office.resubmit(500)["tasks"]
    assert [task["status"] for task in tasks] == ["approved", "rejected", "pending"]
    assert not any("approval_no_longer_counts" in task for task in tasks)


def test_the_list_of_waiting_tasks_says_that_a_request_came_back_and_how(
    empty_office: Office,
) -> None:
    office = empty_office
    office.publish(purchase() | REROUTE)
    office.buy(20_000)

    def sign(user: str) -> tuple[int, str | None]:
        [item] = office.pending(user)
        return item["round"], item.get("resubmitted")

    assert sign("maya") == (1, None)
    assert "resubmitted" not in office.pending("maya")[0]
    office.approve("maya")
    office.reject("fiona", "Too expensive")
    office.resubmit(20_000)
    assert sign("fiona") == (2, "continued where it was rejected")
    office.reject("fiona", "Still too expensive")
    office.resubmit(500)
    assert sign("maya") == (3, "approvals started again")


def test_whoever_words_a_comment_learns_which_approvals_count(lowered: Office) -> None:
    task_id = lowered.task("maya")
    context = lowered.ok("maya", "get_comment_context", task_id=task_id)
    request = lowered.show("maya")
    for fact in ("round", "approvals_count_from_round", "last_resubmission"):
        assert context[fact] == request[fact]
    assert context["approvals_count_from_round"] == 2
    assert [(one["round"], one["comment"]) for one in context["earlier_comments"]] == [
        (1, "Needed"),
        (1, "Too expensive"),
    ]


def test_a_notification_that_is_passed_again_is_sent_and_shown_again(
    empty_office: Office,
) -> None:
    """The people were told about other values, so they are told again."""
    office = empty_office
    raw = purchase() | REROUTE
    raw["nodes"].append(
        {"id": "announce", "type": "sendTask", "name": "Announce", "recipients": OLIVIA_IS_TOLD}
    )
    [first] = [flow for flow in raw["flows"] if flow["id"] == "to_manager"]
    raw["flows"].append({"id": "to_announce", "source": first["source"], "target": "announce"})
    first["source"] = "announce"
    office.publish(raw)
    office.buy(20_000)

    def told() -> list[tuple[str, list[str], int]]:
        return [
            (one["node_id"], one["recipients"], one["times_notified"])
            for one in office.show("dana")["notifications"]
        ]

    def told_by_the_timeline() -> int:
        dana = find_principal(office.store, UserId("dana"))
        with office.store.read() as tx:
            events = get_timeline(tx, dana, "REQ-0001").data.events
        return sum(one.step == "Announce" for event in events for one in event.then_notified)

    assert (told(), told_by_the_timeline()) == ([("announce", ["olivia"], 1)], 1)
    office.reject("maya", "Which one?")
    office.resubmit(20_000)  # continues behind the step
    assert (told(), told_by_the_timeline()) == ([("announce", ["olivia"], 1)], 1)
    office.reject("maya", "Too expensive")
    office.resubmit(500)
    assert (told(), told_by_the_timeline()) == ([("announce", ["olivia"], 2)], 2)


def test_a_request_that_continues_says_so_for_either_reason(office: Office) -> None:
    office.buy(20_000)
    office.approve("maya")
    rule = office.reject("fiona", "Too expensive")["returned"]["on_resubmission"]
    assert "whatever was changed" in rule
    view = office.resubmit(500)
    assert view["last_resubmission"].startswith("The approvals did not start again.")
    assert [step["node_id"] for step in view["current_nodes"]] == ["finance_review"]


def test_the_log_replays_a_request_that_started_again(lowered: Office) -> None:
    lowered.transfer("maya", "marcus")
    lowered.reject("marcus", "Which one?")
    lowered.resubmit(600)
    assert results(lowered) == {"REQ-0001": "matched"}
    lowered.approve("maya")
    assert lowered.show("dana")["status"] == "completed"
    assert results(lowered) == {"REQ-0001": "matched"}


def test_the_page_and_the_timeline_show_only_the_new_path_as_taken(lowered: Office) -> None:
    [request] = board(lowered).requests
    assert (request.round, request.path_from_round) == (2, 2)
    assert (request.taken, request.at) == (["to_manager"], ["manager_approval"])
    steps = {step.node_id: step for step in request.steps}
    assert steps["manager_approval"].status == "pending"
    assert steps["manager_approval"].approved_by == []
    for left in ("amount_check", "finance_review"):
        assert steps[left].status == "not_reached"
    assert request.steps[0].node_id == "manager_approval"
    newest, rejection, *_ = board(lowered).activity
    assert (newest.started_again, newest.route) == (True, ["to_manager"])
    assert not rejection.started_again

    lowered.approve("maya")
    [request] = board(lowered).requests
    assert request.taken == ["to_manager", "to_check", "to_notify", "to_done"]
    assert {step.node_id for step in request.steps if step.status == "not_reached"} == {
        "finance_review"
    }


def test_publishing_only_another_setting_shows_it_as_the_change(office: Office) -> None:
    office.ok("alice", "create_draft_from_published", process_key=PURCHASE)
    draft = purchase() | REROUTE
    office.ok("alice", "update_process_draft", process_key=PURCHASE, definition=draft)
    view = office.ok("alice", "publish_process", process_key=PURCHASE)
    [old], [new] = view["removed"], view["added"]
    assert "whatever was changed" in old and new == view["on_resubmission"]


def test_a_request_under_way_keeps_the_setting_of_its_version(office: Office) -> None:
    office.buy(20_000)
    office.approve("maya")
    office.ok("alice", "create_draft_from_published", process_key=PURCHASE)
    draft = purchase() | REROUTE
    office.ok("alice", "update_process_draft", process_key=PURCHASE, definition=draft)
    office.ok("alice", "publish_process", process_key=PURCHASE)
    office.reject("fiona", "Too expensive")
    view = office.resubmit(500)
    assert [step["node_id"] for step in view["current_nodes"]] == ["finance_review"]
