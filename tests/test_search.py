"""Finding requests and reading the audit log."""

from typing import Any

import pytest
from definitions import PURCHASE
from office import Office
from sqlalchemy import text

from flowforge.examples import load_example

EVERYONE = (
    "alice",
    "dana",
    "evan",
    "maya",
    "fiona",
    "frank",
    "ivan",
    "ines",
    "olivia",
    "marcus",
)


@pytest.fixture
def busy(office: Office) -> Office:
    """REQ-0001 waits for finance, 0002 is complete, 0003 is returned, 0004 waits for marcus."""
    office.buy(8000, "Oscilloscope")
    office.approve("maya", "REQ-0001")
    office.buy(300, "Desk lamp", "evan")
    office.approve("maya", "REQ-0002")
    office.buy(400, "Desk")
    office.reject("maya", "Which size?", "REQ-0003")
    office.buy(500, "Chair", "olivia")
    return office


def found(office: Office, user: str, **filters: Any) -> list[str]:
    view = office.ok(user, "search_requests", **filters)
    assert view["total_matches"] == len(view["requests"]) and view["note"] is None
    return [request["instance_id"][-1] for request in view["requests"]]


def test_a_search_finds_exactly_what_get_instance_shows(busy: Office) -> None:
    ids = ["REQ-0004", "REQ-0003", "REQ-0002", "REQ-0001"]

    def visible(user: str) -> list[str]:
        shown = {id_: busy.call(user, "get_instance", instance_id=id_)["ok"] for id_ in ids}
        return [id_[-1] for id_ in ids if shown[id_]]

    expected = {
        "alice": ["4", "3", "2", "1"],
        "dana": ["3", "1"],
        "evan": ["2"],
        "maya": ["3", "2", "1"],
        "fiona": ["1"],
        "frank": ["1"],
        "ivan": [],
        "ines": [],
        "olivia": ["4"],
        "marcus": ["4"],
    }
    assert {user: found(busy, user) for user in EVERYONE} == expected
    assert {user: visible(user) for user in EVERYONE} == expected

    task_id = busy.task("frank")
    busy.ok("frank", "transfer_task", task_id=task_id, to_user_id="ines")
    assert found(busy, "ines") == visible("ines") == ["1"]
    assert found(busy, "frank") == visible("frank") == ["1"]


def test_no_filter_reaches_a_request_that_the_user_may_not_see(busy: Office) -> None:
    for filters in (
        {"text": "Oscilloscope"},
        {"text": "REQ-0001"},
        {"status": "running"},
        {"process_key": PURCHASE},
        {"involvement": "started_by_me"},
        {"involvement": "waiting_for_me"},
        {"involvement": "acted_on_by_me"},
    ):
        assert found(busy, "ivan", **filters) == []


def test_the_filters(busy: Office) -> None:
    assert found(busy, "alice", status="running") == ["4", "1"]
    assert found(busy, "alice", status="returned") == ["3"]
    assert found(busy, "alice", status="completed") == ["2"]
    assert found(busy, "alice", text="DESK") == ["3", "2"]
    assert found(busy, "alice", text="req-0004") == ["4"]
    assert found(busy, "alice", text="8000") == ["1"]
    assert found(busy, "alice", text="amount") == []  # the name of a field is not a value
    assert found(busy, "alice", text="desk", status="completed") == ["2"]

    busy.publish(load_example("equipment_request"))
    form = {"equipment": "laptop", "estimated_cost": 1800}
    busy.ok("dana", "start_process_instance", process_key="equipment_request", form=form)
    assert found(busy, "dana", process_key="equipment_request") == ["5"]
    assert found(busy, "dana", process_key=PURCHASE) == ["3", "1"]


def test_how_a_user_is_involved(busy: Office) -> None:
    def involved(user: str) -> list[list[str]]:
        ways = ("started_by_me", "waiting_for_me", "acted_on_by_me")
        return [found(busy, user, involvement=way) for way in ways]

    assert involved("dana") == [["3", "1"], [], []]
    assert involved("maya") == [[], [], ["3", "2", "1"]]
    assert involved("fiona") == [[], ["1"], []]
    assert involved("alice") == [[], [], []]  # an admin sees them all, but is in none

    task_id = busy.task("frank")
    busy.ok("frank", "transfer_task", task_id=task_id, to_user_id="ines")
    assert involved("frank") == [[], [], ["1"]]
    assert involved("ines") == [[], ["1"], []]


def test_a_hit_says_where_the_request_waits(busy: Office) -> None:
    hits = busy.ok("alice", "search_requests")["requests"]
    waits = {hit["instance_id"][-1]: (hit["waits_at"], hit["waits_for"]) for hit in hits}
    assert waits == {
        "1": (["Finance review"], ["fiona", "frank"]),
        "2": ([], []),
        "3": ([], ["dana"]),
        "4": (["Department manager approval"], ["marcus"]),
    }
    assert hits[-1] | {"waits_at": 0, "waits_for": 0} == {
        "instance_id": "REQ-0001",
        "process_key": PURCHASE,
        "process_name": "Purchase Approval",
        "applicant_id": "dana",
        "applicant_name": "Dana Lee",
        "status": "running",
        "round": 1,
        "waits_at": 0,
        "waits_for": 0,
    }


def test_a_search_says_when_the_limit_left_something_out(busy: Office) -> None:
    view = busy.ok("alice", "search_requests", limit=3)
    assert [hit["instance_id"][-1] for hit in view["requests"]] == ["4", "3", "2"]
    assert view["total_matches"] == 4 and "newest 3 of 4" in view["note"]
    # The count must not give away that there are others.
    assert busy.ok("dana", "search_requests", limit=1)["total_matches"] == 2


@pytest.mark.parametrize(
    ("filters", "code", "help_"),
    [
        ({"status": "open"}, "INVALID_INPUT", "running, returned, completed"),
        ({"involvement": "mine"}, "INVALID_INPUT", "waiting_for_me"),
        ({"limit": 0}, "INVALID_INPUT", "1 to 50"),
        ({"limit": 51}, "INVALID_INPUT", "1 to 50"),
        ({"process_key": "purchase"}, "NOT_FOUND", PURCHASE),
    ],
)
def test_a_filter_that_makes_no_sense_is_refused_with_help(
    office: Office, filters: dict[str, Any], code: str, help_: str
) -> None:
    assert help_ in office.refused("dana", "search_requests", code, **filters)["message"]


# --- What waits for an approver ---


@pytest.fixture
def swamped(office: Office) -> Office:
    """52 requests wait for maya. The applicant sent a reminder about REQ-0030 and REQ-0040."""
    for number in range(1, 53):
        office.buy(100, "Microscope" if number == 45 else "Desk")
    for instance_id in ("REQ-0040", "REQ-0030", "REQ-0040"):
        office.ok("dana", "remind_approvers", instance_id=instance_id)
    return office


def numbers(view: dict[str, Any]) -> list[int]:
    return [int(item["instance_id"].removeprefix("REQ-")) for item in view["items"]]


def test_the_pending_list_starts_with_what_matters_most_and_says_what_it_left_out(
    swamped: Office,
) -> None:
    order = [30, 40, *(n for n in range(1, 53) if n not in (30, 40))]
    view = swamped.ok("maya", "list_pending_approvals")
    assert numbers(view) == order[:20]
    assert [item["times_reminded"] for item in view["items"][:3]] == [1, 2, 0]
    assert view["total_waiting"] == 52
    assert "first 20 of 52" in view["note"] and "up to 50" in view["note"]

    view = swamped.ok("maya", "list_pending_approvals", limit=3)
    assert numbers(view) == order[:3]
    assert view["total_waiting"] == 52 and "first 3 of 52" in view["note"]

    view = swamped.ok("maya", "list_pending_approvals", limit=50)
    assert numbers(view) == order[:50]
    assert "first 50 of 52" in view["note"] and "raise limit" not in view["note"]

    nothing = {"items": [], "total_waiting": 0, "note": None}
    assert swamped.ok("ivan", "list_pending_approvals") == nothing


def test_a_task_that_the_pending_list_left_out_is_reached_as_its_note_says(
    swamped: Office,
) -> None:
    view = swamped.ok("maya", "list_pending_approvals")
    assert 45 not in numbers(view)
    for part in ("search_requests", '"waiting_for_me"', "text", "get_instance", "task_id"):
        assert part in view["note"]

    waiting = {"involvement": "waiting_for_me"}
    [hit] = swamped.ok("maya", "search_requests", **waiting, text="microscope")["requests"]
    [task] = swamped.show("maya", hit["instance_id"])["tasks"]
    assert (task["status"], task["candidates"]) == ("pending", ["maya"])
    swamped.ok("maya", "approve_request", task_id=task["task_id"])
    assert swamped.ok("maya", "list_pending_approvals")["total_waiting"] == 51


def test_the_pending_list_has_no_note_when_everything_fits(office: Office) -> None:
    office.buy(100)
    office.buy(100)
    view = office.ok("maya", "list_pending_approvals", limit=2)
    assert (numbers(view), view["total_waiting"], view["note"]) == ([1, 2], 2, None)


def test_a_reminder_counts_only_for_the_task_that_it_was_sent_for(office: Office) -> None:
    """REQ-0002 gets a new task after its rejection, and the reminder was for the old one."""
    office.buy(100)
    office.buy(100)
    office.ok("dana", "remind_approvers", instance_id="REQ-0002")
    assert numbers(office.ok("maya", "list_pending_approvals")) == [2, 1]
    office.reject("maya", "Which size?", "REQ-0002")
    office.resubmit(100, "REQ-0002")
    assert numbers(office.ok("maya", "list_pending_approvals")) == [1, 2]


@pytest.mark.parametrize("limit", [0, 51])
def test_a_pending_limit_out_of_bounds_is_refused_with_help(office: Office, limit: int) -> None:
    error = office.refused("maya", "list_pending_approvals", "INVALID_INPUT", limit=limit)
    assert "1 to 50" in error["message"]


# --- Audit ---


def test_the_rows_of_a_request_are_for_those_who_may_see_it(busy: Office) -> None:
    missing = busy.refused("ivan", "get_audit_log", "NOT_FOUND", instance_id="REQ-0009")
    for user in EVERYONE:
        envelope = busy.call(user, "get_audit_log", instance_id="REQ-0001")
        assert envelope["ok"] == (user in ("alice", "dana", "maya", "fiona", "frank"))
        if not envelope["ok"]:
            assert envelope["error"]["message"] == missing["message"].replace("0009", "0001")


def test_the_rows_of_a_request_tell_its_story_and_nothing_about_others(busy: Office) -> None:
    task_id = busy.task("frank")
    busy.refused("maya", "approve_request", "NOT_ASSIGNEE", task_id=task_id)
    busy.refused("ines", "approve_request", "NOT_FOUND", task_id=task_id)
    busy.approve("frank", comment="Within budget")

    view = busy.ok("dana", "get_audit_log", instance_id="REQ-0001")
    rows = [(r["actor_id"], r["tool"], r["outcome"], r["error_code"]) for r in view["rows"]]
    assert rows == [
        ("frank", "approve_request", "ok", None),
        ("ines", "approve_request", "failed", "NOT_FOUND"),
        ("maya", "approve_request", "denied", "NOT_ASSIGNEE"),
        ("maya", "approve_request", "ok", None),
        ("dana", "start_process_instance", "ok", None),
    ]
    newest = view["rows"][0]
    assert (newest["target_type"], newest["target_id"]) == ("instance", "REQ-0001")
    assert newest["detail"]["comment"] == "Within budget"
    assert newest["at"].startswith("2026-12-21T12:")
    assert view["rows"][1]["target_id"] == task_id
    assert (view["total_matches"], view["note"]) == (5, None)


def test_an_id_that_begins_like_another_does_not_bring_its_rows(office: Office) -> None:
    office.buy(100)
    with office.store.write() as tx:
        tx.execute(text("UPDATE audit_log SET target_id = 'REQ-00011' WHERE target_id LIKE 'REQ%'"))
        tx.execute(
            text(
                "INSERT INTO audit_log (at, actor_id, tool, target_type, target_id, outcome) SELECT"
                " at, actor_id, tool, 'task', 'REQ-00011-T2', 'failed' FROM audit_log LIMIT 1"
            )
        )
    assert office.ok("dana", "get_audit_log", instance_id="REQ-0001")["rows"] == []


def test_only_an_admin_reads_the_audit_log_of_everything(busy: Office) -> None:
    for user in EVERYONE[1:]:
        error = busy.refused(user, "get_audit_log", "PERMISSION_DENIED", actor=user)
        assert "instance_id" in error["message"]

    def rows(**filters: Any) -> set[tuple[str, str, str]]:
        found = busy.ok("alice", "get_audit_log", limit=200, **filters)["rows"]
        return {(row["actor_id"], row["tool"], row["outcome"]) for row in found}

    assert ("alice", "create_process", "ok") in rows()
    assert rows(actor="olivia", outcome="ok") == {("olivia", "start_process_instance", "ok")}
    assert rows(tool="reject_request") == {("maya", "reject_request", "ok")}
    assert {row[0] for row in rows(tool="get_audit_log", outcome="denied")} == set(EVERYONE[1:])


def test_the_audit_log_says_when_the_limit_left_something_out(busy: Office) -> None:
    view = busy.ok("alice", "get_audit_log", limit=1, tool="start_process_instance")
    assert [row["target_id"] for row in view["rows"]] == ["REQ-0004"]
    assert view["total_matches"] == 4 and "newest 1 of 4" in view["note"]


@pytest.mark.parametrize(
    ("filters", "help_"),
    [
        ({"actor": "Dana Lee"}, "dana"),
        ({"tool": "approve"}, "approve_request"),
        ({"outcome": "error"}, "denied"),
        ({"limit": 201}, "1 to 200"),
    ],
)
def test_an_audit_filter_that_makes_no_sense_is_refused_with_help(
    office: Office, filters: dict[str, Any], help_: str
) -> None:
    error = office.refused("alice", "get_audit_log", "INVALID_INPUT", **filters)
    assert help_ in error["message"]
