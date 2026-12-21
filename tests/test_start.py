"""Trying a form without creating a request, and starting one safely more than once."""

import threading
from pathlib import Path
from typing import Any

import pytest
from office import PURCHASE, Office, purchase

from flowforge.__main__ import find_principal
from flowforge.core.directory import UserId
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.examples import load_example
from flowforge.usecases import resubmit_request, start_process_instance

FORM = {"item": "Oscilloscope", "amount": 8000}


@pytest.fixture
def office(tmp_path: Path) -> Office:
    office = Office(tmp_path / "flowforge.db")
    office.publish(purchase())
    return office


def simulate(office: Office, user: str = "dana", key: str = PURCHASE, **more: Any) -> Any:
    before = office.dump()
    view = office.ok(user, "simulate_request", process_key=key, **more)
    assert office.dump() == before
    return view


# --- Simulate ---


def test_a_simulation_shows_the_whole_path_and_why(office: Office) -> None:
    view = simulate(office, form=FORM)
    assert (view["version_no"], view["version_status"]) == (1, "published")
    assert view["path"] == [
        {"kind": "start", "node_id": "submitted", "name": "Request submitted", "comes_after": []},
        {
            "kind": "approval",
            "node_id": "manager_approval",
            "name": "Department manager approval",
            "comes_after": ["submitted"],
            "approvers": ["maya"],
            "completion": "any",
        },
        {
            "kind": "choice",
            "node_id": "amount_check",
            "name": "Amount above 5,000 USD?",
            "comes_after": ["manager_approval"],
            "leads_to": "finance_review",
            "reason": 'The condition "amount" > 5000 holds. "amount" is 8000.',
        },
        {
            "kind": "approval",
            "node_id": "finance_review",
            "name": "Finance review",
            "comes_after": ["amount_check"],
            "approvers": ["fiona", "frank"],
            "completion": "any",
        },
        {
            "kind": "notification",
            "node_id": "notify_office",
            "name": "Notify office administration",
            "comes_after": ["finance_review"],
            "recipients": ["olivia"],
        },
        {"kind": "end", "node_id": "done", "name": "Approved", "comes_after": ["notify_office"]},
    ]


def test_a_simulation_explains_the_default_branch(office: Office) -> None:
    path = simulate(office, form=FORM | {"amount": 5000})["path"]
    assert [node["node_id"] for node in path] == [
        "submitted",
        "manager_approval",
        "amount_check",
        "notify_office",
        "done",
    ]
    assert path[2]["leads_to"] == "notify_office"
    assert path[2]["reason"] == (
        'The default branch, because no condition holds: "amount" > 5000. "amount" is 5000.'
    )


def test_a_simulation_shows_what_runs_in_parallel_and_who_all_have_to_approve(
    office: Office,
) -> None:
    office.publish(load_example("supplier_onboarding"))
    form = {
        "supplier": "Northwind",
        "category": "goods",
        "annual_spend": 20_000,
        "handles_personal_data": True,
    }
    path = {n["node_id"]: n for n in simulate(office, key="supplier_onboarding", form=form)["path"]}
    assert path["split"]["kind"] == "fork"
    assert path["contract_review"]["comes_after"] == path["account_setup"]["comes_after"]
    assert path["contract_review"]["completion"] == "all"
    assert path["contract_review"]["approvers"] == ["fiona", "frank"]
    assert path["merge"]["kind"] == "join"
    assert set(path["merge"]["comes_after"]) == {"contract_review", "account_setup"}
    order = list(path)
    assert max(map(order.index, path["merge"]["comes_after"])) < order.index("merge")


@pytest.mark.parametrize(
    ("key", "form"),
    [
        (PURCHASE, {"item": "Desk", "amount": 100}),
        (PURCHASE, FORM),
        ("equipment_request", {"equipment": "laptop", "estimated_cost": 1800}),
        (
            "supplier_onboarding",
            {
                "supplier": "Northwind",
                "category": "goods",
                "annual_spend": 1,
                "handles_personal_data": True,
            },
        ),
    ],
)
def test_a_real_request_does_what_the_simulation_said(
    office: Office, key: str, form: dict[str, Any]
) -> None:
    if key != PURCHASE:
        office.publish(load_example(key))
    path = simulate(office, key=key, form=form)["path"]

    real = office.ok("dana", "start_process_instance", process_key=key, form=form)
    assert real["instance_id"] == "REQ-0001"
    while real["status"] == "running":
        [task, *_] = [task for task in real["tasks"] if task["status"] == "pending"]
        real = office.approve(task["candidates"][0])

    asked: dict[str, set[str]] = {}
    for task in real["tasks"]:
        asked.setdefault(task["node_id"], set()).update(task["candidates"])
    assert asked == {n["node_id"]: set(n["approvers"]) for n in path if n["kind"] == "approval"}
    assert {n["node_id"]: n["recipients"] for n in real["notifications"]} == {
        n["node_id"]: n["recipients"] for n in path if n["kind"] == "notification"
    }
    rows = office.ok("dana", "get_audit_log", instance_id="REQ-0001")["rows"]
    events = [event for row in rows for event in (row["detail"] or {}).get("events", [])]
    taken = {(e["source"], e["target"]) for e in events if e["type"] == "FlowTaken"}
    assert taken == {(source, n["node_id"]) for n in path for source in n["comes_after"]}


@pytest.mark.parametrize(
    ("user", "form", "code"),
    [
        ("dana", {"amount": "8000"}, "INVALID_INPUT"),
        ("dana", FORM | {"amount": 0}, "INVALID_INPUT"),
        ("maya", FORM, "NO_ASSIGNEE"),
    ],
)
def test_a_simulation_fails_exactly_like_a_real_start(
    office: Office, user: str, form: dict[str, Any], code: str
) -> None:
    arguments = {"process_key": PURCHASE, "form": form}
    simulated = office.refused(user, "simulate_request", code, **arguments)
    assert simulated == office.refused(user, "start_process_instance", code, **arguments)


def test_a_step_that_nobody_can_approve_is_found_however_late_it_comes(office: Office) -> None:
    definition = load_example(PURCHASE) | {"key": "it_buying"}
    [finance] = [node for node in definition["nodes"] if node["id"] == "finance_review"]
    finance["assignee"] = {"kind": "user", "user_id": "dana"}
    office.publish(definition)
    simulate(office, key="it_buying", form=FORM | {"amount": 100})
    arguments = {"process_key": "it_buying", "form": FORM}
    office.refused("dana", "simulate_request", "NO_ASSIGNEE", **arguments)


def test_an_admin_tries_a_draft_before_publishing_it(office: Office) -> None:
    office.ok("alice", "create_draft_from_published", process_key=PURCHASE)
    draft = purchase()
    [flow] = [flow for flow in draft["flows"] if "condition" in flow]
    flow["condition"]["value"] = 10_000
    office.ok("alice", "update_process_draft", process_key=PURCHASE, definition=draft)

    def reviewed(**more: Any) -> tuple[int, bool]:
        view = simulate(office, "alice", form=FORM, **more)
        return view["version_no"], "finance_review" in [n["node_id"] for n in view["path"]]

    assert reviewed() == (1, True)
    assert reviewed(version="draft") == (2, False)


def test_only_an_admin_simulates_a_draft_and_a_hidden_process_stays_hidden(office: Office) -> None:
    form = {"equipment": "laptop", "estimated_cost": 1800}
    draft = {"version": "draft", "form": form}
    # The same answer whether or not there is a draft.
    before = office.refused(
        "dana", "simulate_request", "PERMISSION_DENIED", process_key=PURCHASE, **draft
    )
    office.ok("alice", "create_draft_from_published", process_key=PURCHASE)
    assert before == office.refused(
        "dana", "simulate_request", "PERMISSION_DENIED", process_key=PURCHASE, **draft
    )
    office.ok("alice", "create_process", definition=load_example("equipment_request"))
    for more in (draft, {"form": form}):
        office.refused(
            "dana", "simulate_request", "NOT_FOUND", process_key="equipment_request", **more
        )
    error = office.refused(
        "alice", "simulate_request", "INVALID_STATE", process_key="equipment_request", form=form
    )
    assert "'draft'" in error["message"]
    simulate(office, "alice", "equipment_request", **draft)


def test_a_draft_that_cannot_be_simulated(office: Office) -> None:
    arguments = {"process_key": PURCHASE, "form": FORM, "version": "draft"}
    error = office.refused("alice", "simulate_request", "INVALID_STATE", **arguments)
    assert "no draft" in error["message"]
    error = office.refused(
        "alice", "simulate_request", "INVALID_INPUT", **(arguments | {"version": "2"})
    )
    assert "published, draft" in error["message"]

    office.ok("alice", "create_draft_from_published", process_key=PURCHASE)
    broken = purchase()
    [flow] = [flow for flow in broken["flows"] if "condition" in flow]
    flow["condition"]["field"] = "total"
    office.ok("alice", "update_process_draft", process_key=PURCHASE, definition=broken)
    error = office.refused("alice", "simulate_request", "VALIDATION_FAILED", **arguments)
    assert [issue["code"] for issue in error["details"]["issues"]] == ["UNKNOWN_FIELD"]


# --- Idempotency key ---


def start(office: Office, key: str, user: str = "dana", **changes: Any) -> Any:
    arguments = {"process_key": PURCHASE, "form": FORM, "idempotency_key": key} | changes
    return office.ok(user, "start_process_instance", **arguments)


def test_the_same_key_brings_back_the_first_request_and_creates_nothing(office: Office) -> None:
    first = start(office, "k1")
    assert (first["instance_id"], first["is_replay"], first["replay_note"]) == (
        "REQ-0001",
        False,
        None,
    )
    before = office.dump()
    # An optional field that is null is the same as one that was left out.
    again = start(office, "k1", form=FORM | {"justification": None})
    assert office.dump() == before
    assert again["is_replay"] is True and "REQ-0001" in again["replay_note"]
    unchanged = first | {"is_replay": True, "replay_note": again["replay_note"]}
    assert again == unchanged

    assert start(office, "k2")["instance_id"] == "REQ-0002"
    assert start(office, "k1", user="evan")["instance_id"] == "REQ-0003"
    assert len(office.pending("maya")) == 3


def test_a_replay_shows_the_request_as_it_is_now_whatever_changed_since(office: Office) -> None:
    start(office, "k1")
    office.reject("maya", "Too expensive")
    cheaper = FORM | {"amount": 100}
    office.ok("dana", "resubmit_request", instance_id="REQ-0001", form=cheaper)
    office.approve("maya")
    # The new version would refuse the first form.
    office.ok("alice", "create_draft_from_published", process_key=PURCHASE)
    stricter = purchase()
    stricter["form_fields"][2]["required"] = True
    office.ok("alice", "update_process_draft", process_key=PURCHASE, definition=stricter)
    office.ok("alice", "publish_process", process_key=PURCHASE)

    again = start(office, "k1")
    assert (again["instance_id"], again["is_replay"]) == ("REQ-0001", True)
    assert (again["status"], again["form"], again["version_no"]) == ("completed", cheaper, 1)


def test_a_key_cannot_be_used_for_something_else(office: Office) -> None:
    office.publish(load_example("equipment_request"))
    start(office, "k1")

    def refused(**changes: Any) -> str:
        arguments = {"process_key": PURCHASE, "form": FORM, "idempotency_key": "k1"} | changes
        error = office.refused("dana", "start_process_instance", "INVALID_INPUT", **arguments)
        assert error["details"]["instance_id"] == "REQ-0001"
        assert "new key" in error["message"] and "REQ-0001" in error["message"]
        return str(error["message"])

    assert "different form" in refused(form=FORM | {"amount": 9000})
    assert "different form" in refused(form=FORM | {"justification": "Lab"})
    form = {"equipment": "laptop", "estimated_cost": 1800}
    assert "different process" in refused(process_key="equipment_request", form=form)


def test_a_start_that_failed_does_not_use_up_its_key(office: Office) -> None:
    arguments = {"process_key": PURCHASE, "form": {"item": "Desk"}, "idempotency_key": "k1"}
    office.refused("dana", "start_process_instance", "INVALID_INPUT", **arguments)
    assert start(office, "k1")["is_replay"] is False


@pytest.mark.parametrize("key", ["", "  ", "\u200b", "\u3164", " \u2060\t", "x" * 201])
def test_a_key_that_protects_nothing_is_refused(office: Office, key: str) -> None:
    arguments = {"process_key": PURCHASE, "form": FORM, "idempotency_key": key}
    office.refused("dana", "start_process_instance", "INVALID_INPUT", **arguments)


def test_the_same_key_sent_twice_at_once_starts_one_request(office: Office) -> None:
    views: list[Any] = []
    calls = [threading.Thread(target=lambda: views.append(start(office, "k1"))) for _ in range(4)]
    for one in calls:
        one.start()
    for one in calls:
        one.join()
    assert sorted(view["is_replay"] for view in views) == [False, True, True, True]
    assert {view["instance_id"] for view in views} == {"REQ-0001"}
    assert len(office.pending("maya")) == 1


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_a_number_in_a_form_is_finite_at_the_start_and_when_it_is_resubmitted(
    office: Office, number: float
) -> None:
    office.buy(3000)
    office.reject("maya", "Too expensive")
    form = FORM | {"amount": number}
    before = office.dump()
    with office.store.write() as tx:
        dana = find_principal(office.store, UserId("dana"))
        for submit in (
            lambda: start_process_instance(tx, dana, PURCHASE, form),
            lambda: resubmit_request(tx, dana, "REQ-0001", form),
        ):
            with pytest.raises(DomainError) as caught:
                submit()
            assert caught.value.code == ErrorCode.INVALID_INPUT
            assert caught.value.details == {
                "issues": [{"path": "amount", "message": "Expected a finite number."}]
            }
    assert office.dump() == before
