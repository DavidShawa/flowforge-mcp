import copy
import re
from dataclasses import replace
from typing import Any

import pytest

from flowforge.core.definition import ProcessDefinition, ValidatedDefinition
from flowforge.core.directory import Department, DepartmentId, Directory, Role, User, UserId
from flowforge.core.engine import Step, apply, start
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.state import (
    Approve,
    Event,
    FlowTaken,
    Handover,
    InstanceCompleted,
    InstanceId,
    InstanceResubmitted,
    InstanceReturned,
    InstanceState,
    Notified,
    Reject,
    Resubmit,
    TaskApproved,
    TaskCancelled,
    TaskCreated,
    TaskId,
    TaskRejected,
    TaskTransferred,
    TokensJoined,
    Transfer,
)
from flowforge.examples import load_example

ALICE, MARK, OLIVIA = UserId("alice"), UserId("mark"), UserId("olivia")
FIONA, FELIX, IVAN = UserId("fiona"), UserId("felix"), UserId("ivan")


def people(*finance: UserId) -> Directory:
    """Mark manages everyone. Olivia only receives notifications."""
    roles = {ALICE: Role.EMPLOYEE, MARK: Role.MANAGER, OLIVIA: Role.EMPLOYEE, IVAN: Role.IT}
    roles |= {user: Role.FINANCE for user in finance}
    ops = DepartmentId("ops")
    return Directory(
        users={u: User(u, u.title(), ops, frozenset({role})) for u, role in roles.items()},
        departments={ops: Department(ops, "Operations", MARK)},
    )


DIRECTORY = people(FIONA, FELIX)


def definition(raw: dict[str, Any]) -> ValidatedDefinition:
    return ValidatedDefinition(ProcessDefinition.model_validate(raw))


PURCHASE = definition(load_example("purchase_approval"))
EQUIPMENT = definition(load_example("equipment_request"))


def start_purchase(
    amount: float, applicant: UserId = ALICE, directory: Directory = DIRECTORY
) -> Step:
    form = {"item": "desk", "amount": amount}
    return start(PURCHASE, directory, InstanceId("P-1"), applicant, form)


def start_equipment() -> Step:
    form = {"equipment": "laptop", "estimated_cost": 1200}
    return start(EQUIPMENT, DIRECTORY, InstanceId("E-1"), ALICE, form)


def pending(state: InstanceState) -> dict[str, TaskId]:
    return {task.node_id: task.id for task in state.tasks if task.status == "pending"}


def approve(
    defn: ValidatedDefinition,
    state: InstanceState,
    node_id: str,
    actor: UserId,
    directory: Directory = DIRECTORY,
) -> Step:
    return apply(defn, directory, state, Approve(pending(state)[node_id], actor))


def flows(events: tuple[Event, ...]) -> list[str]:
    return [event.flow_id for event in events if isinstance(event, FlowTaken)]


def error(
    defn: ValidatedDefinition, state: InstanceState, task_id: TaskId, actor: UserId
) -> ErrorCode:
    with pytest.raises(DomainError) as caught:
        apply(defn, DIRECTORY, state, Approve(task_id, actor))
    return caught.value.code


def test_start_stops_at_the_applicants_manager() -> None:
    state, events = start_purchase(8000)
    task_id = pending(state)["manager_approval"]
    assert events == (
        FlowTaken("to_manager", "submitted", "manager_approval"),
        TaskCreated(task_id, "manager_approval", frozenset({MARK})),
    )
    assert (state.status, state.round) == ("running", 1)


@pytest.mark.parametrize("amount", [3000, 5000])
def test_purchase_up_to_the_limit_skips_finance(amount: float) -> None:
    state, _ = start_purchase(amount)
    task_id = pending(state)["manager_approval"]
    state, events = approve(PURCHASE, state, "manager_approval", MARK)
    assert events == (
        TaskApproved(task_id, "manager_approval", MARK),
        FlowTaken("to_check", "manager_approval", "amount_check"),
        FlowTaken("to_notify", "amount_check", "notify_office"),
        Notified("notify_office", frozenset({OLIVIA})),
        FlowTaken("to_done", "notify_office", "done"),
        InstanceCompleted(),
    )
    assert (state.status, state.tokens) == ("completed", ())


def test_purchase_above_the_limit_needs_any_one_finance_approval() -> None:
    state, _ = start_purchase(8000)
    first = pending(state)["manager_approval"]
    state, events = approve(PURCHASE, state, "manager_approval", MARK)
    second = pending(state)["finance_review"]
    assert events == (
        TaskApproved(first, "manager_approval", MARK),
        FlowTaken("to_check", "manager_approval", "amount_check"),
        FlowTaken("to_finance", "amount_check", "finance_review"),
        TaskCreated(second, "finance_review", frozenset({FIONA, FELIX})),
    )
    assert state.status == "running"

    state, events = approve(PURCHASE, state, "finance_review", FELIX)
    assert events == (
        TaskApproved(second, "finance_review", FELIX),
        FlowTaken("finance_to_notify", "finance_review", "notify_office"),
        Notified("notify_office", frozenset({OLIVIA})),
        FlowTaken("to_done", "notify_office", "done"),
        InstanceCompleted(),
    )
    assert state.status == "completed"


def test_the_first_matching_flow_wins_over_later_matches_and_an_earlier_default() -> None:
    raw = load_example("purchase_approval")
    by_id = {flow["id"]: flow for flow in raw["flows"]}
    broader = {"field": "amount", "op": "gt", "value": 100}
    shortcut = {"id": "to_end", "source": "amount_check", "target": "done", "condition": broader}
    others = [f for f in raw["flows"] if f["source"] != "amount_check"]
    default, finance = by_id["to_notify"], by_id["to_finance"]

    def branch_taken(*ordered: dict[str, Any]) -> str:
        defn = definition(raw | {"flows": [*others, *ordered]})
        form = {"item": "desk", "amount": 8000}
        state, _ = start(defn, DIRECTORY, InstanceId("P-1"), ALICE, form)
        return flows(approve(defn, state, "manager_approval", MARK)[1])[1]

    assert branch_taken(default, finance, shortcut) == "to_finance"
    assert branch_taken(default, shortcut, finance) == "to_end"


@pytest.mark.parametrize(
    "order",
    [
        [("it_review", IVAN, "it_done"), ("finance_review", FIONA, "finance_done")],
        [("finance_review", FIONA, "finance_done"), ("it_review", IVAN, "it_done")],
    ],
)
def test_equipment_waits_at_the_join_for_both_reviews(order: list[tuple[str, UserId, str]]) -> None:
    (first, first_actor, first_flow), (second, second_actor, second_flow) = order
    state, events = start_equipment()
    assert flows(events) == ["to_split", "to_it", "to_finance"]
    assert pending(state).keys() == {"it_review", "finance_review"}

    task_id, other_id = pending(state)[first], pending(state)[second]
    state, events = approve(EQUIPMENT, state, first, first_actor)
    assert events == (
        TaskApproved(task_id, first, first_actor),
        FlowTaken(first_flow, first, "merge"),
    )
    assert state.status == "running"
    assert pending(state) == {second: other_id}

    state, events = approve(EQUIPMENT, state, second, second_actor)
    assert events == (
        TaskApproved(other_id, second, second_actor),
        FlowTaken(second_flow, second, "merge"),
        TokensJoined("merge"),
        FlowTaken("to_done", "merge", "done"),
        InstanceCompleted(),
    )
    assert state.status == "completed"


def test_ids_share_one_counter() -> None:
    state, _ = start_equipment()
    tokens = [re.fullmatch(r"K(\d+)", token.id) for token in state.tokens]
    tasks = [re.fullmatch(r"E-1-T(\d+)", task.id) for task in state.tasks]
    numbers = [int(match[1]) for match in [*tokens, *tasks] if match]
    assert len(numbers) == len(set(numbers)) == 4
    assert max(numbers) < state.next_seq


def test_approval_records_who_acted_and_their_comment() -> None:
    state, _ = start_purchase(8000)
    task_id = pending(state)["manager_approval"]
    state, _ = apply(PURCHASE, DIRECTORY, state, Approve(task_id, MARK, "Within budget"))
    task = next(task for task in state.tasks if task.id == task_id)
    assert (task.status, task.acted_by, task.comment) == ("approved", MARK, "Within budget")


def test_a_task_cannot_be_approved_twice() -> None:
    state, _ = start_purchase(8000)
    task_id = pending(state)["manager_approval"]
    running, _ = approve(PURCHASE, state, "manager_approval", MARK)
    assert running.status == "running"
    assert error(PURCHASE, running, task_id, MARK) is ErrorCode.INVALID_STATE

    completed, _ = approve(PURCHASE, running, "finance_review", FIONA)
    assert error(PURCHASE, completed, task_id, MARK) is ErrorCode.INVALID_STATE


def test_a_pending_task_cannot_be_approved_when_its_instance_is_not_running() -> None:
    state, _ = start_purchase(8000)
    returned = replace(state, status="returned")
    task_id = pending(state)["manager_approval"]
    assert error(PURCHASE, returned, task_id, MARK) is ErrorCode.INVALID_STATE
    assert error(PURCHASE, returned, task_id, FIONA) is ErrorCode.NOT_ASSIGNEE


def test_only_a_candidate_may_approve() -> None:
    state, _ = start_purchase(8000)
    task_id = pending(state)["manager_approval"]
    assert error(PURCHASE, state, task_id, FIONA) is ErrorCode.NOT_ASSIGNEE
    assert error(PURCHASE, state, task_id, ALICE) is ErrorCode.NOT_ASSIGNEE

    state, _ = approve(PURCHASE, state, "manager_approval", MARK)
    assert error(PURCHASE, state, task_id, FIONA) is ErrorCode.NOT_ASSIGNEE


def message(state: InstanceState, task_id: TaskId, actor: UserId) -> str:
    with pytest.raises(DomainError) as caught:
        apply(PURCHASE, DIRECTORY, state, Approve(task_id, actor))
    return caught.value.message


def test_a_refused_approval_points_to_the_tools_that_help() -> None:
    state, _ = start_purchase(8000)
    task_id = pending(state)["manager_approval"]
    refused = message(state, task_id, FIONA)
    assert task_id in refused and "list_pending_approvals" in refused
    assert "fiona" not in refused and "mark" not in refused

    approved, _ = approve(PURCHASE, state, "manager_approval", MARK)
    returned = replace(state, status="returned")
    for late, status in ((approved, "approved"), (returned, "returned")):
        handled = message(late, task_id, MARK)
        assert task_id in handled and status in handled
        assert "get_instance" in handled and "P-1" in handled.replace(task_id, "")
        assert "list_pending_approvals" in handled


def test_an_unstaffed_step_is_named_for_the_admin() -> None:
    with pytest.raises(DomainError) as caught:
        start_purchase(8000, applicant=FIONA, directory=people(FIONA))
    assert "Finance review" in caught.value.message
    assert "admin" in caught.value.message
    assert "fiona" not in caught.value.message


def test_an_unknown_task_is_not_found() -> None:
    state, _ = start_purchase(8000)
    assert error(PURCHASE, state, TaskId("P-1-T999"), MARK) is ErrorCode.NOT_FOUND


def test_the_applicant_is_left_out_of_the_candidates() -> None:
    state, _ = start_purchase(8000, applicant=FIONA)
    state, _ = approve(PURCHASE, state, "manager_approval", MARK)
    task = next(task for task in state.tasks if task.node_id == "finance_review")
    assert task.candidates == {FELIX}


def test_start_fails_when_the_applicant_is_the_only_candidate() -> None:
    with pytest.raises(DomainError) as caught:
        start_purchase(3000, applicant=MARK)
    assert caught.value.code is ErrorCode.NO_ASSIGNEE
    assert caught.value.details == {"node_id": "manager_approval"}


def test_start_fails_when_a_later_step_on_the_path_cannot_be_staffed() -> None:
    with pytest.raises(DomainError) as caught:
        start_purchase(8000, applicant=FIONA, directory=people(FIONA))
    assert caught.value.code is ErrorCode.NO_ASSIGNEE
    assert caught.value.details == {"node_id": "finance_review"}


def test_start_ignores_an_unstaffed_step_on_a_branch_not_taken() -> None:
    state, events = start_purchase(3000, applicant=FIONA, directory=people(FIONA))
    assert pending(state).keys() == {"manager_approval"}
    assert flows(events) == ["to_manager"]


def test_start_checks_the_steps_behind_a_join() -> None:
    raw = load_example("equipment_request")
    next(f for f in raw["flows"] if f["id"] == "to_done")["target"] = "sign_off"
    raw["nodes"].append(
        {
            "type": "userTask",
            "id": "sign_off",
            "name": "Sign-off",
            "assignee": {"kind": "user", "user_id": "alice"},
        }
    )
    raw["flows"].append({"id": "signed", "source": "sign_off", "target": "done"})
    form = {"equipment": "laptop", "estimated_cost": 1200}

    state, _ = start(definition(raw), DIRECTORY, InstanceId("E-1"), OLIVIA, form)
    assert pending(state).keys() == {"it_review", "finance_review"}
    with pytest.raises(DomainError) as caught:
        start(definition(raw), DIRECTORY, InstanceId("E-1"), ALICE, form)
    assert caught.value.details == {"node_id": "sign_off"}


def test_approval_fails_when_the_next_step_lost_its_only_approver_since_the_start() -> None:
    state, _ = start_purchase(8000)
    with pytest.raises(DomainError) as caught:
        approve(PURCHASE, state, "manager_approval", MARK, people())
    assert caught.value.code is ErrorCode.NO_ASSIGNEE
    assert caught.value.details == {"node_id": "finance_review"}
    assert pending(state).keys() == {"manager_approval"}


@pytest.mark.parametrize(
    ("recipients", "expected"),
    [
        ({"kind": "user", "user_id": "alice"}, {ALICE}),
        ({"kind": "applicant"}, {ALICE}),
        ({"kind": "applicant_manager"}, {MARK}),
        ({"kind": "role", "role": "finance"}, {FIONA, FELIX}),
        ({"kind": "role", "role": "admin"}, set()),
    ],
)
def test_notification_reaches_everyone_the_rule_names(
    recipients: dict[str, str], expected: set[UserId]
) -> None:
    defn = definition(
        {
            "key": "notice",
            "name": "Notice",
            "form_fields": [],
            "nodes": [
                {"type": "startEvent", "id": "begin", "name": "Begin"},
                {"type": "sendTask", "id": "tell", "name": "Tell", "recipients": recipients},
                {"type": "endEvent", "id": "end", "name": "End"},
            ],
            "flows": [
                {"id": "f1", "source": "begin", "target": "tell"},
                {"id": "f2", "source": "tell", "target": "end"},
            ],
        }
    )
    state, events = start(defn, DIRECTORY, InstanceId("N-1"), ALICE, {})
    assert events == (
        FlowTaken("f1", "begin", "tell"),
        Notified("tell", frozenset(expected)),
        FlowTaken("f2", "tell", "end"),
        InstanceCompleted(),
    )
    assert state.status == "completed"


def test_apply_leaves_the_given_state_alone_and_is_repeatable() -> None:
    state, _ = start_equipment()
    before = copy.deepcopy(state)
    first = approve(EQUIPMENT, state, "it_review", IVAN)
    assert state == before
    assert first[0] != before
    assert approve(EQUIPMENT, state, "it_review", IVAN) == first


# --- Everyone has to approve ---


def finance_sign_off(completion: str | None) -> ValidatedDefinition:
    """The purchase example, whose finance review now names how many have to approve."""
    raw = load_example("purchase_approval")
    [step] = [node for node in raw["nodes"] if node["id"] == "finance_review"]
    if completion:
        step["completion"] = completion
    return definition(raw)


TOGETHER = finance_sign_off("all")
GRACE = UserId("grace")
THREE = people(FIONA, FELIX, GRACE)


def at_finance(applicant: UserId = ALICE, directory: Directory = THREE) -> InstanceState:
    form = {"item": "desk", "amount": 8000}
    state, _ = start(TOGETHER, directory, InstanceId("P-1"), applicant, form)
    return approve(TOGETHER, state, "manager_approval", MARK, directory)[0]


def waiting_for(state: InstanceState) -> list[UserId]:
    return sorted(u for task in state.tasks if task.status == "pending" for u in task.candidates)


def act_as(state: InstanceState, user: UserId) -> TaskId:
    [task] = [t for t in state.tasks if t.status == "pending" and user in t.candidates]
    return task.id


def sign(state: InstanceState, user: UserId) -> Step:
    return apply(TOGETHER, THREE, state, Approve(act_as(state, user), user))


def turn_down(state: InstanceState, user: UserId, comment: str = "Too expensive") -> Step:
    return apply(TOGETHER, THREE, state, Reject(act_as(state, user), user, comment))


def send_again(state: InstanceState, **changes: Any) -> Step:
    form = {**state.form, **changes}
    return apply(TOGETHER, THREE, state, Resubmit(state.applicant, form))


def test_a_step_for_everyone_is_complete_only_after_the_last_approval() -> None:
    state = at_finance()
    assert waiting_for(state) == [FELIX, FIONA, GRACE]
    for user, left in ((FIONA, [FELIX, GRACE]), (GRACE, [FELIX])):
        state, events = sign(state, user)
        assert flows(events) == []
        assert (state.status, waiting_for(state)) == ("running", left)
    state, events = sign(state, FELIX)
    assert flows(events) == ["finance_to_notify", "to_done"]
    assert state.status == "completed"


def test_nobody_can_approve_for_someone_else_in_a_step_for_everyone() -> None:
    state = at_finance()
    assert error(TOGETHER, state, act_as(state, FELIX), FIONA) is ErrorCode.NOT_ASSIGNEE
    signed, _ = sign(state, FIONA)
    assert error(TOGETHER, signed, act_as(state, FIONA), FIONA) is ErrorCode.INVALID_STATE


def test_a_step_for_everyone_leaves_the_applicant_out() -> None:
    assert waiting_for(at_finance(applicant=FIONA)) == [FELIX, GRACE]


def test_start_finds_a_later_step_for_everyone_that_has_nobody() -> None:
    form = {"item": "desk", "amount": 8000}
    with pytest.raises(DomainError) as caught:
        start(TOGETHER, people(FIONA), InstanceId("P-1"), FIONA, form)
    assert caught.value.code is ErrorCode.NO_ASSIGNEE
    assert caught.value.details == {"node_id": "finance_review"}


def test_one_approval_is_enough_unless_the_step_says_otherwise() -> None:
    assert finance_sign_off(None) == finance_sign_off("any") != TOGETHER


# --- Reject and resubmit ---


def test_a_rejection_returns_the_request_and_a_resubmission_asks_the_same_person_again() -> None:
    state, _ = start_purchase(3000)
    first = pending(state)["manager_approval"]

    returned, events = apply(PURCHASE, DIRECTORY, state, Reject(first, MARK, "Which desk?"))
    assert events == (TaskRejected(first, "manager_approval", MARK), InstanceReturned())
    assert (returned.status, returned.round, returned.tokens) == ("returned", 1, state.tokens)
    [task] = returned.tasks
    assert (task.status, task.acted_by, task.comment) == ("rejected", MARK, "Which desk?")

    form = {"item": "standing desk", "amount": 900}
    again, events = apply(PURCHASE, DIRECTORY, returned, Resubmit(ALICE, form))
    second = pending(again)["manager_approval"]
    assert second != first
    assert events == (
        InstanceResubmitted(2, state.form, form),
        TaskCreated(second, "manager_approval", frozenset({MARK})),
    )
    assert (again.status, again.round, again.form) == ("running", 2, form)
    assert again.tokens == state.tokens

    final, _ = approve(PURCHASE, again, "manager_approval", MARK)
    assert final.status == "completed"


def test_a_rejection_in_one_branch_stops_the_other_and_a_resubmission_restores_both() -> None:
    state, _ = start_equipment()
    it, finance = pending(state)["it_review"], pending(state)["finance_review"]

    returned, events = apply(EQUIPMENT, DIRECTORY, state, Reject(it, IVAN, "Take a monitor"))
    assert events == (
        TaskRejected(it, "it_review", IVAN),
        TaskCancelled(finance, "finance_review", it),
        InstanceReturned(),
    )
    assert pending(returned) == {}
    assert {t.id: (t.status, t.cancelled_by) for t in returned.tasks} == {
        it: ("rejected", None),
        finance: ("cancelled", it),
    }

    again, _ = apply(EQUIPMENT, DIRECTORY, returned, Resubmit(ALICE, state.form))
    assert pending(again).keys() == {"it_review", "finance_review"}
    halfway, _ = approve(EQUIPMENT, again, "finance_review", FELIX)
    assert (halfway.status, pending(halfway).keys()) == ("running", {"it_review"})
    assert approve(EQUIPMENT, halfway, "it_review", IVAN)[0].status == "completed"


def test_a_branch_that_was_already_approved_is_not_asked_again() -> None:
    state, _ = approve(EQUIPMENT, start_equipment()[0], "it_review", IVAN)
    task_id = pending(state)["finance_review"]
    returned, _ = apply(EQUIPMENT, DIRECTORY, state, Reject(task_id, FIONA, "Too much"))
    again, _ = apply(EQUIPMENT, DIRECTORY, returned, Resubmit(ALICE, state.form))
    assert pending(again).keys() == {"finance_review"}
    assert approve(EQUIPMENT, again, "finance_review", FIONA)[0].status == "completed"


def test_an_approval_from_before_the_rejection_still_counts_in_a_step_for_everyone() -> None:
    state, _ = sign(at_finance(), FIONA)
    returned, _ = turn_down(state, FELIX)
    assert returned.status == "returned" and waiting_for(returned) == []

    again, _ = send_again(returned, amount=6000)
    assert waiting_for(again) == [FELIX, GRACE]
    again, _ = sign(again, GRACE)
    assert (again.status, waiting_for(again)) == ("running", [FELIX])
    assert sign(again, FELIX)[0].status == "completed"


def test_a_second_rejection_restores_only_what_was_still_open() -> None:
    state, _ = sign(at_finance(), FIONA)
    state, _ = send_again(turn_down(state, FELIX)[0])
    state, _ = sign(state, GRACE)
    returned, events = turn_down(state, FELIX, "Still too expensive")
    assert [type(event) for event in events] == [TaskRejected, InstanceReturned]

    state, _ = send_again(returned, amount=5500)
    assert (state.round, waiting_for(state)) == (3, [FELIX])
    state, _ = sign(state, FELIX)
    assert state.status == "completed"
    assert len({task.id for task in state.tasks}) == len(state.tasks)


def test_a_passed_gateway_is_not_decided_again_but_one_ahead_uses_the_new_form() -> None:
    at_manager, _ = start_purchase(3000)
    task_id = pending(at_manager)["manager_approval"]
    returned, _ = apply(PURCHASE, DIRECTORY, at_manager, Reject(task_id, MARK, "Wrong price"))
    more = {"item": "desk", "amount": 8000}
    again, _ = apply(PURCHASE, DIRECTORY, returned, Resubmit(ALICE, more))
    again, _ = approve(PURCHASE, again, "manager_approval", MARK)
    assert pending(again).keys() == {"finance_review"}

    returned, _ = apply(
        PURCHASE, DIRECTORY, again, Reject(pending(again)["finance_review"], FIONA, "Too much")
    )
    less = {"item": "desk", "amount": 10}
    again, _ = apply(PURCHASE, DIRECTORY, returned, Resubmit(ALICE, less))
    assert pending(again).keys() == {"finance_review"}


def test_a_new_form_that_leads_to_a_step_nobody_can_approve_is_refused() -> None:
    only_fiona = people(FIONA)
    state, _ = start_purchase(3000, applicant=FIONA, directory=only_fiona)
    task_id = pending(state)["manager_approval"]
    returned, _ = apply(PURCHASE, only_fiona, state, Reject(task_id, MARK, "Wrong price"))
    with pytest.raises(DomainError) as caught:
        apply(PURCHASE, only_fiona, returned, Resubmit(FIONA, {"item": "desk", "amount": 8000}))
    assert caught.value.code is ErrorCode.NO_ASSIGNEE
    assert caught.value.details == {"node_id": "finance_review"}


def refusal(state: InstanceState, command: Approve | Reject | Resubmit) -> DomainError:
    with pytest.raises(DomainError) as caught:
        apply(PURCHASE, DIRECTORY, state, command)
    return caught.value


def test_only_an_assignee_of_an_open_task_can_reject() -> None:
    state, _ = start_purchase(8000)
    task_id = pending(state)["manager_approval"]
    unknown = refusal(state, Reject(TaskId("P-1-T999"), MARK, "No"))
    assert unknown.code is ErrorCode.NOT_FOUND
    for outsider in (FIONA, ALICE):
        assert refusal(state, Reject(task_id, outsider, "No")).code is ErrorCode.NOT_ASSIGNEE
    approved, _ = approve(PURCHASE, state, "manager_approval", MARK)
    late = refusal(approved, Reject(task_id, MARK, "No"))
    assert late.code is ErrorCode.INVALID_STATE and "get_instance" in late.message


def test_nothing_can_be_decided_on_a_returned_request() -> None:
    state, _ = start_equipment()
    it, finance = pending(state)["it_review"], pending(state)["finance_review"]
    returned, _ = apply(EQUIPMENT, DIRECTORY, state, Reject(it, IVAN, "No"))
    for task_id, actor in ((it, IVAN), (finance, FIONA)):
        for command in (Approve(task_id, actor), Reject(task_id, actor, "No")):
            assert refusal(returned, command).code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize("comment", ["", " \n"])
def test_a_rejection_needs_a_reason(comment: str) -> None:
    state, _ = start_purchase(8000)
    refused = refusal(state, Reject(pending(state)["manager_approval"], MARK, comment))
    assert refused.code is ErrorCode.INVALID_INPUT


def test_only_the_applicant_can_resubmit_and_only_a_returned_request() -> None:
    running, _ = start_purchase(3000)
    task_id = pending(running)["manager_approval"]
    returned, _ = apply(PURCHASE, DIRECTORY, running, Reject(task_id, MARK, "No"))
    completed, _ = approve(PURCHASE, running, "manager_approval", MARK)

    for state in (running, returned, completed):
        denied = refusal(state, Resubmit(MARK, state.form))
        assert denied.code is ErrorCode.PERMISSION_DENIED
    for state, advice in ((running, "get_instance"), (completed, "start_process_instance")):
        early = refusal(state, Resubmit(ALICE, state.form))
        assert early.code is ErrorCode.INVALID_STATE and advice in early.message


# --- Transfer ---


def test_a_transfer_swaps_one_candidate_and_moves_no_token() -> None:
    state, _ = start_purchase(8000)
    state, _ = approve(PURCHASE, state, "manager_approval", MARK)
    task_id = pending(state)["finance_review"]

    after, events = apply(PURCHASE, DIRECTORY, state, Transfer(task_id, FIONA, IVAN, "Holiday"))

    assert events == (TaskTransferred(task_id, "finance_review", FIONA, IVAN),)
    assert after.tokens == state.tokens and after.next_seq == state.next_seq
    first, task = after.tasks
    assert first == state.tasks[0]
    assert (task.candidates, task.status) == ({FELIX, IVAN}, "pending")
    assert task.handovers == (Handover(FIONA, IVAN, "Holiday"),)
    assert error(PURCHASE, after, task_id, FIONA) == ErrorCode.NOT_ASSIGNEE
    done, _ = approve(PURCHASE, after, "finance_review", IVAN)
    assert done.status == "completed"


def test_a_company_with_nobody_left_to_take_a_task_says_so() -> None:
    small = Directory(
        users={user: DIRECTORY.users[user] for user in (ALICE, MARK)},
        departments=DIRECTORY.departments,
    )
    state, _ = start_purchase(100)
    task_id = pending(state)["manager_approval"]
    with pytest.raises(DomainError) as caught:
        apply(PURCHASE, small, state, Transfer(task_id, MARK, ALICE))
    assert caught.value.code == ErrorCode.INVALID_INPUT
    assert caught.value.details and caught.value.details["can_receive"] == []
    assert "nobody else can take this task" in caught.value.message
