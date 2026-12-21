"""Transfers, reminders and help with a comment."""

from pathlib import Path
from typing import Any

import pytest
from office import PURCHASE, Office, purchase


@pytest.fixture
def office(tmp_path: Path) -> Office:
    office = Office(tmp_path / "flowforge.db")
    office.publish(purchase())
    return office


@pytest.fixture
def countersigned(tmp_path: Path) -> Office:
    """REQ-0001 by dana waits for both fiona and frank."""
    office = Office(tmp_path / "flowforge.db")
    office.publish(purchase(countersigned=True))
    office.buy()
    office.approve("maya")
    return office


def transfer(office: Office, giver: str, receiver: str, **arguments: Any) -> Any:
    task_id = office.task(giver)
    return office.ok(giver, "transfer_task", task_id=task_id, to_user_id=receiver, **arguments)


def resubmit(office: Office, amount: float = 6000) -> Any:
    form = {"item": "Oscilloscope", "amount": amount}
    return office.ok("dana", "resubmit_request", instance_id="REQ-0001", form=form)


def current(view: Any) -> Any:
    [step] = view["current_nodes"]
    return step


# --- Transfer ---


def test_the_receiver_of_a_task_decides_and_the_giver_no_longer_can(office: Office) -> None:
    office.buy(3000)
    task_id = office.task("maya")
    moved = transfer(office, "maya", "marcus", comment="  I am away this week ")
    assert (moved["from_user_id"], moved["to_user_id"]) == ("maya", "marcus")
    assert (moved["node_name"], moved["comment"]) == (
        "Department manager approval",
        "I am away this week",
    )

    assert office.pending("maya") == []
    [item] = office.pending("marcus")
    assert item["task_id"] == task_id
    assert item["transferred_to_you_by"] == {
        "user_id": "maya",
        "name": "Maya Chen",
        "comment": "I am away this week",
    }
    for tool, more in (
        ("approve_request", {}),
        ("reject_request", {"comment": "No"}),
        ("transfer_task", {"to_user_id": "evan"}),
        ("get_comment_context", {}),
    ):
        office.refused("maya", tool, "NOT_ASSIGNEE", task_id=task_id, **more)

    done = office.approve("marcus")
    assert (done["status"], done["tasks"][0]["acted_by"]) == ("completed", "marcus")
    # The giver had a task on it, so they can still follow it.
    [task] = office.show("maya")["tasks"]
    assert task["transfers"] == [
        {"from_user_id": "maya", "to_user_id": "marcus", "comment": "I am away this week"}
    ]


def test_the_other_assignees_keep_a_task_that_one_of_them_transfers(office: Office) -> None:
    office.buy()
    office.approve("maya")
    transfer(office, "frank", "ines")

    assert current(office.show("dana"))["waiting_for"] == ["fiona", "ines"]
    [for_fiona], [for_ines] = office.pending("fiona"), office.pending("ines")
    assert for_fiona["task_id"] == for_ines["task_id"]
    assert for_fiona["transferred_to_you_by"] is None
    assert for_ines["transferred_to_you_by"]["user_id"] == "frank"
    assert office.approve("fiona")["status"] == "completed"
    assert office.pending("ines") == []


def test_a_transfer_inside_a_step_for_everyone_replaces_one_of_them(countersigned: Office) -> None:
    transfer(countersigned, "frank", "ines")
    step = current(countersigned.approve("ines"))
    assert (step["approved_by"], step["waiting_for"]) == (["ines"], ["fiona"])
    assert countersigned.approve("fiona")["status"] == "completed"


@pytest.mark.parametrize("fiona_has_approved", [False, True])
def test_nobody_gets_two_tasks_of_a_step_for_everyone(
    countersigned: Office, fiona_has_approved: bool
) -> None:
    if fiona_has_approved:
        countersigned.approve("fiona")
    error = countersigned.refused(
        "frank",
        "transfer_task",
        "INVALID_INPUT",
        task_id=countersigned.task("frank"),
        to_user_id="fiona",
    )
    assert "Fiona Walsh already has a task at the same step" in error["message"]
    able = {person["user_id"] for person in error["details"]["can_receive"]}
    assert able == {"alice", "evan", "maya", "ivan", "ines", "olivia", "marcus"}


def test_who_cannot_receive_a_task(office: Office) -> None:
    office.buy()
    office.approve("maya")
    task_id = office.task("frank")

    def refused(code: str, receiver: str) -> str:
        arguments = {"task_id": task_id, "to_user_id": receiver}
        error = office.refused("frank", "transfer_task", code, **arguments)
        able = {person["user_id"] for person in error["details"]["can_receive"]}
        assert able == {"alice", "evan", "maya", "ivan", "ines", "olivia", "marcus"}
        assert "ines (Ines Costa)" in error["message"]
        return str(error["message"])

    assert "no user with the id 'Ines Costa'" in refused("NOT_FOUND", "Ines Costa")
    assert "Dana Lee is the applicant" in refused("INVALID_INPUT", "dana")
    assert "Fiona Walsh is already an assignee" in refused("INVALID_INPUT", "fiona")
    assert "Frank Osei is already an assignee" in refused("INVALID_INPUT", "frank")


def test_only_a_current_assignee_transfers_a_task_and_only_while_it_is_pending(
    office: Office,
) -> None:
    office.buy()
    task_id = office.task("maya")
    arguments = {"task_id": task_id, "to_user_id": "evan"}
    for user in ("dana", "alice"):  # the applicant and an admin
        office.refused(user, "transfer_task", "NOT_ASSIGNEE", **arguments)
    unknown = {"task_id": "REQ-0001-T99", "to_user_id": "evan"}
    office.refused("maya", "transfer_task", "NOT_FOUND", **unknown)

    office.approve("maya")
    office.refused("maya", "transfer_task", "INVALID_STATE", **arguments)


def test_a_task_of_a_returned_request_is_not_transferred(countersigned: Office) -> None:
    franks = countersigned.task("frank")
    fionas = countersigned.task("fiona")
    countersigned.reject("fiona", "Too expensive")
    for user, task_id, status in (("fiona", fionas, "rejected"), ("frank", franks, "cancelled")):
        arguments = {"task_id": task_id, "to_user_id": "ines"}
        error = countersigned.refused(user, "transfer_task", "INVALID_STATE", **arguments)
        assert f"already {status}" in error["message"]


def test_a_transferred_task_stays_with_the_receiver_in_the_next_round(
    countersigned: Office,
) -> None:
    transfer(countersigned, "frank", "ines", comment="You know this supplier")
    countersigned.reject("fiona", "Too expensive")
    form = {"item": "Oscilloscope", "amount": 6000}
    countersigned.ok("dana", "resubmit_request", instance_id="REQ-0001", form=form)

    assert countersigned.pending("frank") == []
    [item] = countersigned.pending("ines")
    assert item["transferred_to_you_by"]["comment"] == "You know this supplier"
    countersigned.approve("ines")
    assert countersigned.approve("fiona")["status"] == "completed"


def test_a_receiver_can_transfer_a_task_back(office: Office) -> None:
    office.buy(3000)
    transfer(office, "maya", "marcus")
    transfer(office, "marcus", "maya", comment="Not mine to decide")
    [item] = office.pending("maya")
    assert item["transferred_to_you_by"]["user_id"] == "marcus"
    assert office.approve("maya")["status"] == "completed"


def test_a_confirmation_from_before_a_transfer_does_not_count(office: Office) -> None:
    office.buy(3000)
    task_id = office.task("maya")
    asked = office.call("maya", "approve_request", tokens=True, task_id=task_id)
    token = asked["error"]["details"]["confirmation_token"]
    transfer(office, "maya", "marcus")
    arguments = {"task_id": task_id, "confirmation_token": token}
    office.refused("maya", "approve_request", "NOT_ASSIGNEE", tokens=True, **arguments)


TASK_TOOLS: list[tuple[str, dict[str, str]]] = [
    ("approve_request", {}),
    ("reject_request", {"comment": "No"}),
    ("transfer_task", {"to_user_id": "evan"}),
    ("get_comment_context", {}),
]


@pytest.mark.parametrize(("tool", "more"), TASK_TOOLS)
@pytest.mark.parametrize("tokens", [False, True])
def test_an_outsider_cannot_tell_a_task_from_one_that_does_not_exist(
    office: Office, tool: str, more: dict[str, str], tokens: bool
) -> None:
    office.buy()
    held = office.task("maya")

    def answer(user: str, task_id: str) -> Any:
        return office.refused(user, tool, "NOT_FOUND", tokens=tokens, task_id=task_id, **more)

    for user in ("evan", "fiona"):  # an employee, and someone who may have to approve later
        hidden, missing = answer(user, held), answer(user, "REQ-0001-T99")
        assert hidden["message"] == missing["message"].replace("REQ-0001-T99", held)
        assert hidden["details"] == missing["details"]

    office.approve("maya")  # a task that is over is as hidden as a pending one
    assert answer("evan", held) == {
        "code": "NOT_FOUND",
        "message": missing["message"].replace("REQ-0001-T99", held),
        "details": None,
    }


@pytest.mark.parametrize(("tool", "more"), TASK_TOOLS)
def test_whoever_sees_the_request_is_told_that_the_task_is_not_theirs(
    office: Office, tool: str, more: dict[str, str]
) -> None:
    office.buy()
    task_id = office.task("maya")
    transfer(office, "maya", "marcus")
    for user in ("dana", "maya", "alice"):  # the applicant, a former holder and an admin
        office.refused(user, tool, "NOT_ASSIGNEE", task_id=task_id, **more)


# Each looks empty: a zero-width space, a Hangul filler, a word joiner and a soft hyphen.
LOOKS_EMPTY = ["\u200b", "\u3164", " \u2060\t\u00ad\n", "\ufe0f\u200d"]


@pytest.mark.parametrize("comment", LOOKS_EMPTY)
def test_a_comment_that_shows_nothing_is_no_comment(office: Office, comment: str) -> None:
    office.buy(3000)
    task_id = office.task("maya")
    error = office.refused(
        "maya", "reject_request", "INVALID_INPUT", task_id=task_id, comment=comment
    )
    assert "needs a comment" in error["message"]

    assert transfer(office, "maya", "marcus", comment=comment)["comment"] is None
    [item] = office.pending("marcus")
    assert item["transferred_to_you_by"]["comment"] is None
    [task] = office.approve("marcus", comment=comment)["tasks"]
    assert task["comment"] is None


def test_a_comment_keeps_the_invisible_characters_between_visible_ones(office: Office) -> None:
    office.buy(3000)
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"  # one emoji, joined by U+200D
    [task] = office.approve("maya", comment=f" {family} ")["tasks"]
    assert task["comment"] == family


# --- Remind ---


def test_a_reminder_reaches_everyone_who_holds_a_pending_task(countersigned: Office) -> None:
    countersigned.approve("fiona")
    first = countersigned.ok("dana", "remind_approvers", instance_id="REQ-0001")
    assert first["recipients"] == ["frank"]
    second = countersigned.ok("dana", "remind_approvers", instance_id="REQ-0001")
    assert second["reminded_at"] > first["reminded_at"]

    [item] = countersigned.pending("frank")
    assert (item["times_reminded"], item["last_reminded_at"]) == (2, second["reminded_at"])
    assert countersigned.show("dana")["reminders"] == [
        {"reminded_at": sent["reminded_at"], "recipients": ["frank"]} for sent in (first, second)
    ]


def test_a_reminder_is_about_the_tasks_that_were_pending_then(office: Office) -> None:
    office.buy()
    office.buy()
    assert office.ok("dana", "remind_approvers", instance_id="REQ-0001")["recipients"] == ["maya"]
    assert [item["times_reminded"] for item in office.pending("maya")] == [1, 0]

    office.approve("maya")
    [item] = office.pending("frank")
    assert (item["times_reminded"], item["last_reminded_at"]) == (0, None)


def test_only_the_applicant_reminds_and_others_do_not_learn_that_it_exists(office: Office) -> None:
    office.buy()
    for user in ("maya", "alice"):
        office.refused(user, "remind_approvers", "PERMISSION_DENIED", instance_id="REQ-0001")
    hidden = office.refused("evan", "remind_approvers", "NOT_FOUND", instance_id="REQ-0001")
    missing = office.refused("evan", "remind_approvers", "NOT_FOUND", instance_id="REQ-0002")
    assert hidden["message"] == missing["message"].replace("REQ-0002", "REQ-0001")


def test_there_is_nobody_to_remind_on_a_returned_or_completed_request(office: Office) -> None:
    office.buy(3000)
    office.reject("maya", "Which model?")
    error = office.refused("dana", "remind_approvers", "INVALID_STATE", instance_id="REQ-0001")
    assert "resubmit_request" in error["message"]

    form = {"item": "Oscilloscope MX4", "amount": 3000}
    office.ok("dana", "resubmit_request", instance_id="REQ-0001", form=form)
    office.approve("maya")
    error = office.refused("dana", "remind_approvers", "INVALID_STATE", instance_id="REQ-0001")
    assert "completed" in error["message"] and "resubmit_request" not in error["message"]


def test_a_reminder_does_not_undo_a_confirmation_that_is_under_way(office: Office) -> None:
    office.buy(3000)
    task_id = office.task("maya")
    asked = office.call("maya", "approve_request", tokens=True, task_id=task_id)
    token = asked["error"]["details"]["confirmation_token"]
    office.ok("dana", "remind_approvers", instance_id="REQ-0001")
    arguments = {"task_id": task_id, "confirmation_token": token}
    approved = office.ok("maya", "approve_request", tokens=True, **arguments)
    assert approved["instance"]["status"] == "completed"


# --- Help with a comment ---


def test_the_context_of_a_comment_has_the_request_and_what_was_said_before(
    countersigned: Office,
) -> None:
    countersigned.reject("fiona", "Too expensive")
    form = {"item": "Oscilloscope", "amount": 6000}
    countersigned.ok("dana", "resubmit_request", instance_id="REQ-0001", form=form)
    transfer(countersigned, "frank", "ines", comment="You know this supplier")
    transfer(countersigned, "ines", "ivan")
    countersigned.reject("fiona", "Ask for a quote")
    countersigned.ok("dana", "resubmit_request", instance_id="REQ-0001", form=form)
    countersigned.approve("fiona", comment="Fair price")

    task_id = countersigned.task("ivan")
    context = countersigned.ok("ivan", "get_comment_context", task_id=task_id)
    assert (context["instance_id"], context["round"], context["form"]) == ("REQ-0001", 3, form)
    assert context["form_fields_left_empty"] == ["justification"]
    assert context["step"] == {
        "node_id": "finance_review",
        "name": "Finance review",
        "completion": "all",
        "approved_by": ["fiona"],
        "waiting_for": ["ivan"],
    }
    said = [
        (one["round"], one["written_by"], one["written_when"], one["comment"])
        for one in context["earlier_comments"]
    ]
    assert said == [
        (1, "fiona", "rejecting", "Too expensive"),
        (2, "fiona", "rejecting", "Ask for a quote"),
        (2, "frank", "transferring", "You know this supplier"),
        (3, "fiona", "approving", "Fair price"),
    ]


def test_the_precedents_are_the_five_newest_decisions_at_the_same_step(office: Office) -> None:
    for _ in range(7):
        office.approve("maya", office.buy(), comment="Boss")
    # Decided in another order than they were started.
    for number in (1, 6, 2, 5, 3, 4):
        office.approve("frank", f"REQ-000{number}", comment=f"Fine {number}")
    office.approve("maya", office.buy())
    office.reject("fiona", "Rent one", "REQ-0008")

    context = office.ok("frank", "get_comment_context", task_id=office.task("frank", "REQ-0007"))
    assert context["earlier_comments"][0]["comment"] == "Boss"
    precedents = context["decisions_on_other_requests"]
    assert [(one["instance_id"], one["decision"], one["comment"]) for one in precedents] == [
        ("REQ-0008", "rejected", "Rent one"),
        ("REQ-0004", "approved", "Fine 4"),
        ("REQ-0003", "approved", "Fine 3"),
        ("REQ-0005", "approved", "Fine 5"),
        ("REQ-0002", "approved", "Fine 2"),
    ]
    assert [one["decided_by"] for one in precedents] == ["fiona", *["frank"] * 4]
    assert precedents[0]["decided_at"] > precedents[1]["decided_at"]


def test_a_precedent_never_comes_from_a_request_that_the_approver_may_not_see(
    office: Office,
) -> None:
    office.buy(100, user="olivia")
    office.approve("marcus", "REQ-0001", comment="Only for operations")
    office.buy(100)
    office.approve("maya", "REQ-0002", comment="For engineering")
    office.buy(100)

    context = office.ok("maya", "get_comment_context", task_id=office.task("maya", "REQ-0003"))
    precedents = context["decisions_on_other_requests"]
    assert [one["comment"] for one in precedents] == ["For engineering"]


def test_a_decision_on_an_older_version_is_a_precedent_too(office: Office) -> None:
    office.buy(100)
    office.approve("maya", comment="Fine")
    office.ok("alice", "create_draft_from_published", process_key=PURCHASE)
    office.ok("alice", "publish_process", process_key=PURCHASE)
    office.buy(100)
    context = office.ok("maya", "get_comment_context", task_id=office.task("maya", "REQ-0002"))
    assert [one["comment"] for one in context["decisions_on_other_requests"]] == ["Fine"]


def test_only_an_assignee_of_a_pending_task_gets_help_with_a_comment(office: Office) -> None:
    office.buy()
    task_id = office.task("maya")
    for user in ("dana", "alice"):
        office.refused(user, "get_comment_context", "NOT_ASSIGNEE", task_id=task_id)
    office.approve("maya")
    office.refused("maya", "get_comment_context", "INVALID_STATE", task_id=task_id)


def notes(office: Office, user: str) -> list[tuple[int, str, str]]:
    """The round, the writer and the text of every transfer note that this approver gets to read."""
    context = office.ok(user, "get_comment_context", task_id=office.task(user))
    return [
        (one["round"], one["written_by"], one["comment"])
        for one in context["earlier_comments"]
        if one["written_when"] == "transferring"
    ]


def test_a_transfer_note_that_is_repeated_is_not_lost(office: Office) -> None:
    office.buy(3000)
    transfer(office, "maya", "marcus", comment="Please cover")
    transfer(office, "marcus", "maya", comment="Back to you")
    transfer(office, "maya", "marcus", comment="Please cover")
    assert notes(office, "marcus") == [
        (1, "maya", "Please cover"),
        (1, "marcus", "Back to you"),
        (1, "maya", "Please cover"),
    ]


def test_a_note_is_repeated_in_a_later_round_and_inherited_ones_are_not(office: Office) -> None:
    office.buy(3000)
    transfer(office, "maya", "marcus", comment="Please cover")
    office.reject("marcus", "Which model?")
    resubmit(office, 3000)
    assert notes(office, "marcus") == [(1, "maya", "Please cover")]

    transfer(office, "marcus", "maya", comment="Back to you")
    transfer(office, "maya", "marcus", comment="Please cover")
    office.reject("marcus", "Which model?")
    resubmit(office, 3000)
    assert notes(office, "marcus") == [
        (1, "maya", "Please cover"),
        (2, "marcus", "Back to you"),
        (2, "maya", "Please cover"),
    ]
    first, second, third = office.show("dana")["tasks"]
    please = {"from_user_id": "maya", "to_user_id": "marcus", "comment": "Please cover"}
    back = {"from_user_id": "marcus", "to_user_id": "maya", "comment": "Back to you"}
    assert (first["inherited_transfers"], first["transfers"]) == ([], [please])
    assert (second["inherited_transfers"], second["transfers"]) == ([please], [back, please])
    assert (third["inherited_transfers"], third["transfers"]) == ([please, back, please], [])


def test_each_task_of_a_step_for_everyone_inherits_only_its_own_transfers(
    countersigned: Office,
) -> None:
    transfer(countersigned, "frank", "ines", comment="Please cover")
    countersigned.reject("fiona", "Too expensive")
    resubmit(countersigned)
    # The two tasks swap their holders, with notes that were used before.
    transfer(countersigned, "ines", "ivan", comment="Please cover")
    transfer(countersigned, "fiona", "ines", comment="Please cover")
    transfer(countersigned, "ines", "fiona", comment="Please cover")
    transfer(countersigned, "fiona", "ines", comment="Please cover")

    tasks = [t for t in countersigned.show("dana")["tasks"] if t["round"] == 2]
    moves = [
        [[(t["from_user_id"], t["to_user_id"]) for t in task[kind]] for task in tasks]
        for kind in ("inherited_transfers", "transfers")
    ]
    assert moves == [
        [[], [("frank", "ines")]],
        [[("fiona", "ines"), ("ines", "fiona"), ("fiona", "ines")], [("ines", "ivan")]],
    ]
    assert notes(countersigned, "ivan") == [
        (1, "frank", "Please cover"),
        *[(2, writer, "Please cover") for writer in ("fiona", "ines", "fiona", "ines")],
    ]


def test_a_task_that_is_new_in_a_later_round_inherits_nothing(office: Office) -> None:
    office.buy()
    transfer(office, "maya", "marcus", comment="Please cover")
    office.reject("marcus", "Which model?")
    resubmit(office)
    office.approve("marcus")
    transfer(office, "frank", "ines", comment="Please cover")
    task = office.show("dana")["tasks"][-1]
    assert (task["round"], task["inherited_transfers"]) == (2, [])
    assert [one["from_user_id"] for one in task["transfers"]] == ["frank"]
