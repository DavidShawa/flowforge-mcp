import json
import os
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from databases import environment, execute
from definitions import PURCHASE, purchase
from office import Office

from flowforge import web
from flowforge.core.definition import ProcessDefinition
from flowforge.core.validation import IssueCode
from flowforge.examples import load_example
from flowforge.policy import POLICY
from flowforge.store import insert_process
from flowforge.web.board import Board, read_board
from flowforge.web.layout import layout


def board(office: Office) -> Board:
    with office.store.read() as tx:
        return read_board(tx)


# --- Layout ---


def test_a_layout_runs_forward_and_a_long_flow_passes_beside_the_steps_it_skips() -> None:
    grid = layout("abcd", [("a", "b"), ("b", "c"), ("b", "d"), ("c", "d")])
    assert [grid.nodes[node].rank for node in "abcd"] == [0, 1, 2, 3]
    [passing] = grid.via[2]
    assert passing.rank == 2 and abs(passing.lane - grid.nodes["c"].lane) >= 1
    assert [len(via) for via in grid.via] == [0, 0, 1, 0]


def test_no_two_steps_share_a_place() -> None:
    nodes = [f"n{i}" for i in range(60)]
    flows = [(nodes[i], nodes[(i * 7 + 3) % 60]) for i in range(60)]
    flows += [(nodes[i], nodes[(i * 11 + 5) % 60]) for i in range(60)]
    places = sorted((p.rank, p.lane) for p in layout(nodes, flows).nodes.values())
    for (rank, lane), (other_rank, other_lane) in zip(places, places[1:], strict=False):
        assert rank != other_rank or other_lane - lane >= 0.99


@pytest.mark.parametrize("flows", [[("a", "a")], [("a", "b"), ("b", "a")], []])
def test_a_layout_takes_any_draft(flows: list[tuple[str, str]]) -> None:
    grid = layout("ab", flows)
    assert set(grid.nodes) == {"a", "b"} and len(grid.via) == len(flows)


# --- Board ---


def test_an_empty_database_gives_an_empty_board(empty_office: Office) -> None:
    empty = board(empty_office)
    assert (empty.processes, empty.requests, empty.activity) == ([], [], [])
    assert len(empty.people) == 10


def test_a_request_shows_its_route_and_who_was_told(office: Office) -> None:
    office.buy()
    office.approve("maya", comment="For the lab")

    [shown] = board(office).requests
    assert shown.taken == ["to_manager", "to_check", "to_finance"]
    assert shown.at == ["finance_review"]
    assert [(task.status, task.acted_by) for task in shown.tasks] == [
        ("approved", "maya"),
        ("pending", None),
    ]
    newest = board(office).activity[0]
    assert newest.route == ["to_check", "to_finance"]
    assert (newest.request_id, newest.comment) == ("REQ-0001", "For the lab")

    office.approve("frank")
    [shown] = board(office).requests
    assert (shown.status, shown.at) == ("completed", [])
    assert shown.notified == {"notify_office": ["olivia"]}


def equipment(office: Office) -> str:
    """A request that waits for the reviews of IT and of finance side by side."""
    office.publish(load_example("equipment_request"))
    form = {"equipment": "laptop", "estimated_cost": 1800}
    view = office.ok("dana", "start_process_instance", process_key="equipment_request", form=form)
    return str(view["instance_id"])


def test_a_join_keeps_the_copy_that_arrived_first(office: Office) -> None:
    equipment(office)
    office.approve("ines")
    assert sorted(board(office).requests[0].at) == ["finance_review", "merge"]


@pytest.fixture
def half_approved(countersigned: Office) -> Office:
    """REQ-0001 by dana, which fiona has approved and which still needs frank."""
    countersigned.approve("fiona")
    return countersigned


def at_finance(office: Office) -> list[tuple[int, str, list[str], str | None]]:
    [request] = board(office).requests
    return [
        (task.round, task.status, task.candidates, task.acted_by)
        for task in request.tasks
        if task.node_id == "finance_review"
    ]


def test_a_countersigned_step_shows_who_has_approved_and_who_is_awaited(
    half_approved: Office,
) -> None:
    [version] = board(half_approved).processes[0].versions
    assert {node.id: node.completion for node in version.nodes if node.completion} == {
        "manager_approval": "any",
        "finance_review": "all",
    }
    assert at_finance(half_approved) == [
        (1, "approved", ["fiona"], "fiona"),
        (1, "pending", ["frank"], None),
    ]


def test_a_rejected_request_shows_who_sent_it_back_and_why(half_approved: Office) -> None:
    assert board(half_approved).requests[0].returned_by is None

    half_approved.reject("frank", "Rent one instead")
    [request] = board(half_approved).requests
    assert (request.status, request.round, request.at) == ("returned", 1, ["finance_review"])
    [rejected] = [task for task in request.tasks if task.task_id == request.returned_by]
    assert (rejected.node_id, rejected.status) == ("finance_review", "rejected")
    assert (rejected.acted_by, rejected.comment) == ("frank", "Rent one instead")
    newest = board(half_approved).activity[0]
    assert (newest.tool, newest.request_id, newest.comment, newest.changes, newest.route) == (
        "reject_request",
        "REQ-0001",
        "Rent one instead",
        None,
        [],
    )


def test_a_cancelled_task_names_the_rejection_that_cancelled_it(office: Office) -> None:
    equipment(office)
    office.reject("ines", "Pick a monitor")
    [request] = board(office).requests
    assert request.returned_by is not None
    assert {task.node_id: (task.status, task.cancelled_by) for task in request.tasks} == {
        "it_review": ("rejected", None),
        "finance_review": ("cancelled", request.returned_by),
    }


def test_a_resubmission_starts_a_round_and_shows_what_changed(half_approved: Office) -> None:
    half_approved.reject("frank", "Rent one instead")
    form = {"item": "Oscilloscope", "amount": 6000, "justification": "Rented"}
    half_approved.resubmit(6000, justification="Rented")

    [request] = board(half_approved).requests
    assert (request.status, request.round, request.returned_by) == ("running", 2, None)
    assert request.form == form
    assert at_finance(half_approved) == [
        (1, "approved", ["fiona"], "fiona"),
        (1, "rejected", ["frank"], "frank"),
        (2, "pending", ["frank"], None),
    ]
    newest = board(half_approved).activity[0]
    assert newest.tool == "resubmit_request" and newest.changes is not None
    assert {name: (c.before, c.after) for name, c in newest.changes.items()} == {
        "amount": (8000, 6000),
        "justification": (None, "Rented"),
    }

    half_approved.reject("frank", "Still too much")
    half_approved.resubmit(6000, justification="Rented")
    assert board(half_approved).requests[0].round == 3
    assert board(half_approved).activity[0].changes == {}


def test_a_transferred_task_shows_its_new_holder_and_the_note(half_approved: Office) -> None:
    half_approved.transfer("frank", "ines", comment="You know them")
    assert at_finance(half_approved)[1] == (1, "pending", ["ines"], None)
    newest = board(half_approved).activity[0]
    assert (newest.tool, newest.request_id, newest.comment, newest.route, newest.lookup) == (
        "transfer_task",
        "REQ-0001",
        "You know them",
        [],
        False,
    )
    assert newest.to == ["ines"]


def transfers(
    office: Office, round_: int, kind: str = "transfers"
) -> list[tuple[str, str, str | None]]:
    """From whom, to whom and the note, for every task of this round."""
    [request] = board(office).requests
    return [
        (transfer.from_user_id, transfer.to_user_id, transfer.comment)
        for task in request.tasks
        if task.round == round_
        for transfer in getattr(task, kind)
    ]


def test_a_task_keeps_its_own_transfers_apart_from_those_before_a_resubmission(
    half_approved: Office,
) -> None:
    assert transfers(half_approved, 1) == []
    half_approved.transfer("frank", "ines", comment="You know them")
    half_approved.transfer("ines", "ivan")
    passed_on = [("frank", "ines", "You know them"), ("ines", "ivan", None)]
    assert transfers(half_approved, 1) == passed_on

    half_approved.reject("ivan", "Rent one instead")
    half_approved.resubmit()
    assert transfers(half_approved, 2) == []
    assert transfers(half_approved, 2, "inherited_transfers") == passed_on

    half_approved.transfer("ivan", "ines", comment="You know them")
    assert transfers(half_approved, 2) == [("ivan", "ines", "You know them")]
    assert transfers(half_approved, 2, "inherited_transfers") == passed_on


def test_a_request_shows_when_its_approvers_were_reminded(half_approved: Office) -> None:
    assert board(half_approved).requests[0].reminders == []
    times = []
    for _ in range(2):
        half_approved.time += timedelta(hours=6)
        half_approved.ok("dana", "remind_approvers", instance_id="REQ-0001")
        times.append(half_approved.time)

    [request] = board(half_approved).requests
    assert [(r.reminded_at, r.recipients) for r in request.reminders] == [
        (times[0], ["frank"]),
        (times[1], ["frank"]),
    ]
    newest = board(half_approved).activity[0]
    assert (newest.tool, newest.request_id, newest.to, newest.lookup) == (
        "remind_approvers",
        "REQ-0001",
        ["frank"],
        False,
    )


def test_a_repeated_start_is_told_from_the_first_one(office: Office) -> None:
    start = {"process_key": PURCHASE, "form": {"item": "Oscilloscope", "amount": 8000}}
    for _ in range(2):
        office.ok("dana", "start_process_instance", **start, idempotency_key="osc-1")
    now = board(office)
    assert [request.id for request in now.requests] == ["REQ-0001"]
    again, first = now.activity[:2]
    assert [(e.tool, e.request_id, e.outcome) for e in (again, first)] == [
        ("start_process_instance", "REQ-0001", "ok")
    ] * 2
    assert (first.is_replay, first.route) == (False, ["to_manager"])
    assert (again.is_replay, again.route) == (True, [])


def test_a_dry_run_belongs_to_its_process_and_moves_no_request(half_approved: Office) -> None:
    before = board(half_approved).requests
    form = {"item": "Oscilloscope", "amount": 8000}
    half_approved.ok("dana", "simulate_request", process_key=PURCHASE, form=form)
    assert board(half_approved).requests == before
    newest = board(half_approved).activity[0]
    assert (newest.process_key, newest.version_no, newest.request_id, newest.route) == (
        "purchase_approval",
        1,
        None,
        [],
    )


def test_a_form_field_shows_its_smallest_value(office: Office) -> None:
    [version] = board(office).processes[0].versions
    assert {field.name: field.min for field in version.form} == {
        "item": None,
        "amount": 0.01,
        "justification": None,
    }


def test_every_version_is_shown_and_only_drafts_have_issues(office: Office) -> None:
    office.ok("alice", "create_draft_from_published", process_key=PURCHASE)
    definition = purchase()
    definition["flows"][2]["condition"]["field"] = "total"
    office.ok("alice", "update_process_draft", process_key=PURCHASE, definition=definition)
    [process] = board(office).processes
    assert process.current_version == 1
    draft, published = process.versions
    assert [issue.code for issue in draft.issues] == ["UNKNOWN_FIELD"]
    assert published.issues == []
    assert {f.id: f.condition for f in published.flows if f.condition} == {
        "to_finance": "amount > 5000"
    }
    assert [flow.id for flow in published.flows if flow.is_default] == ["to_notify"]
    assert {node.id: node.assignee.kind for node in published.nodes if node.assignee} == {
        "manager_approval": "applicant_manager",
        "finance_review": "role",
        "notify_office": "user",
    }


def test_a_draft_with_repeated_ids_and_loose_ends_is_drawn(empty_office: Office) -> None:
    definition = purchase()
    definition["nodes"].append(definition["nodes"][1])
    definition["flows"].append({"id": "loose", "source": "done", "target": "nowhere"})
    with empty_office.store.write() as tx:
        insert_process(tx, ProcessDefinition.model_validate(definition))
    [version] = board(empty_office).processes[0].versions
    assert len(version.nodes) == 6 and "loose" not in [flow.id for flow in version.flows]
    assert {issue.code for issue in version.issues} >= {"DUPLICATE_ID", "DANGLING_FLOW"}


def test_a_refused_approval_belongs_to_its_request(office: Office) -> None:
    office.buy()
    task_id = office.task("maya")
    office.refused("dana", "approve_request", "NOT_ASSIGNEE", task_id=task_id)
    entry = board(office).activity[0]
    assert (entry.request_id, entry.task_id, entry.outcome, entry.error_code) == (
        "REQ-0001",
        "REQ-0001-T2",
        "denied",
        "NOT_ASSIGNEE",
    )


# --- How each step stands. The page draws this as it is, so every rule about it is tested here. ---

NOBODY = {
    "approved_by": [],
    "waiting_for": [],
    "rejected_by": None,
    "cancelled_for": [],
    "transfers": [],
    "held_by": [],
}


def steps(office: Office, instance_id: str = "REQ-0001") -> dict[str, Any]:
    """The steps of a request as JSON, by node. Whatever is empty is left out."""
    [request] = [r for r in board(office).requests if r.id == instance_id]
    found = [step.model_dump() for step in request.steps]
    assert all(step.keys() == NOBODY.keys() | {"node_id", "status"} for step in found)
    return {
        step["node_id"]: {
            name: value
            for name, value in step.items()
            if name != "node_id" and value != NOBODY.get(name)
        }
        for step in found
    }


APPROVED_BY_MAYA = {"status": "approved", "approved_by": ["maya"]}
PASSED = {"status": "passed"}
NOT_REACHED = {"status": "not_reached"}


def test_every_step_says_whether_it_is_passed_current_or_not_reached(
    half_approved: Office,
) -> None:
    assert steps(half_approved) == {
        "submitted": PASSED,
        "manager_approval": APPROVED_BY_MAYA,
        "amount_check": PASSED,
        "finance_review": {
            "status": "pending",
            "approved_by": ["fiona"],
            "waiting_for": ["frank"],
            "held_by": ["frank"],
        },
        "notify_office": NOT_REACHED,
        "done": NOT_REACHED,
    }
    half_approved.approve("frank")
    assert steps(half_approved) == {
        "submitted": PASSED,
        "manager_approval": APPROVED_BY_MAYA,
        "amount_check": PASSED,
        "finance_review": {"status": "approved", "approved_by": ["fiona", "frank"]},
        "notify_office": PASSED,
        "done": PASSED,
    }


def test_a_step_on_a_branch_that_was_not_taken_is_not_reached(office: Office) -> None:
    office.buy(300)
    office.approve("maya")
    assert steps(office)["finance_review"] == NOT_REACHED
    assert steps(office)["done"] == PASSED


def test_a_returned_request_is_with_its_applicant_at_the_step_that_rejected_it(
    half_approved: Office,
) -> None:
    half_approved.reject("frank", "Rent one instead")
    assert steps(half_approved)["finance_review"] == {
        "status": "rejected",
        "approved_by": ["fiona"],
        "rejected_by": "frank",
        "held_by": ["dana"],
    }
    assert steps(half_approved)["manager_approval"] == APPROVED_BY_MAYA


def test_a_step_names_those_whom_its_rejection_spared_a_decision(countersigned: Office) -> None:
    countersigned.reject("fiona", "Rent one instead")
    assert steps(countersigned)["finance_review"] == {
        "status": "rejected",
        "rejected_by": "fiona",
        "cancelled_for": ["frank"],
        "held_by": ["dana"],
    }


def test_a_second_round_forgets_the_rejection_and_keeps_the_approval(
    half_approved: Office,
) -> None:
    half_approved.reject("frank", "Rent one instead")
    half_approved.resubmit()
    waiting = {
        "status": "pending",
        "approved_by": ["fiona"],
        "waiting_for": ["frank"],
        "held_by": ["frank"],
    }
    assert steps(half_approved)["finance_review"] == waiting

    half_approved.reject("frank", "Still too much")
    assert steps(half_approved)["finance_review"]["rejected_by"] == "frank"
    half_approved.resubmit()
    assert steps(half_approved)["finance_review"] == waiting


def test_a_transferred_task_is_with_its_receiver_and_names_its_last_transfer(
    half_approved: Office,
) -> None:
    def handed_over(giver: str, receiver: str, comment: str | None) -> dict[str, Any]:
        last = {"from_user_id": giver, "to_user_id": receiver, "comment": comment}
        return {
            "status": "pending",
            "approved_by": ["fiona"],
            "waiting_for": [receiver],
            "transfers": [last],
            "held_by": [receiver],
        }

    half_approved.transfer("frank", "ines", comment="You know them")
    assert steps(half_approved)["finance_review"] == handed_over("frank", "ines", "You know them")
    half_approved.transfer("ines", "ivan")
    last = handed_over("ines", "ivan", None)
    assert steps(half_approved)["finance_review"] == last

    # The task of the next round goes to the same person, so what is said about it stays true.
    half_approved.reject("ivan", "Rent one instead")
    half_approved.resubmit()
    assert steps(half_approved)["finance_review"] == last


def test_people_are_named_in_the_order_of_their_tasks(countersigned: Office) -> None:
    countersigned.transfer("fiona", "marcus")
    countersigned.transfer("frank", "alice")
    step = steps(countersigned)["finance_review"]
    assert step["waiting_for"] == step["held_by"] == ["marcus", "alice"]
    assert [one["from_user_id"] for one in step["transfers"]] == ["fiona", "frank"]


def test_parallel_branches_stand_apart_until_they_join(office: Office) -> None:
    equipment(office)
    it, finance = ["ines", "ivan"], ["fiona", "frank"]
    for_finance = {"status": "pending", "waiting_for": finance, "held_by": finance}
    assert steps(office) == {
        "submitted": PASSED,
        "split": PASSED,
        "it_review": {"status": "pending", "waiting_for": it, "held_by": it},
        "finance_review": for_finance,
        "merge": NOT_REACHED,
        "done": NOT_REACHED,
    }
    office.approve("ines")
    joined = steps(office)
    assert joined["it_review"] == {"status": "approved", "approved_by": ["ines"]}
    assert (joined["finance_review"], joined["merge"]) == (for_finance, {"status": "joining"})

    office.reject("frank", "Too dear")
    returned = steps(office)
    assert returned["it_review"] == {"status": "approved", "approved_by": ["ines"]}
    assert returned["finance_review"] == {
        "status": "rejected",
        "rejected_by": "frank",
        "held_by": ["dana"],
    }
    assert returned["merge"] == {"status": "joining"}


def test_a_rejection_on_one_branch_stops_the_other(office: Office) -> None:
    equipment(office)
    office.reject("ines", "Pick a monitor")
    returned = steps(office)
    assert returned["it_review"] == {
        "status": "rejected",
        "rejected_by": "ines",
        "held_by": ["dana"],
    }
    assert returned["finance_review"] == {
        "status": "cancelled",
        "cancelled_for": ["fiona", "frank"],
        "held_by": ["dana"],
    }


def test_the_steps_that_wait_are_those_that_get_instance_shows_in_the_same_order(
    office: Office,
) -> None:
    """In this process, the branches leave the fork in the reverse order of the list of steps."""
    definition = load_example("equipment_request")
    fork = definition["flows"][1:3]
    definition["flows"][1:3] = reversed(fork)
    office.publish(definition)
    form = {"equipment": "laptop", "estimated_cost": 1800}
    office.ok("dana", "start_process_instance", process_key="equipment_request", form=form)
    waiting = [
        (step.node_id, step.approved_by, sorted(step.waiting_for))
        for step in board(office).requests[0].steps
        if step.status == "pending"
    ]
    assert [node_id for node_id, *_ in waiting] == ["finance_review", "it_review"]
    assert waiting == [
        (step["node_id"], step["approved_by"], step["waiting_for"])
        for step in office.show("dana")["current_nodes"]
    ]


# --- The page and its stream, from a real process ---


@pytest.fixture
def page(empty_office: Office) -> Iterator[str]:
    process = subprocess.Popen(
        [sys.executable, "-m", "flowforge", "watch", "--port", "0"],
        env=os.environ | environment(empty_office.path),
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline().startswith("Watching")
    yield process.stdout.readline().split()[-1]
    process.terminate()
    assert process.wait(timeout=10) is not None


def next_board(stream: Any) -> dict[str, Any]:
    while True:
        line = stream.readline().decode()
        if line.startswith("data: "):
            return dict(json.loads(line.removeprefix("data: ")))


def test_a_change_by_another_process_reaches_an_open_page(empty_office: Office, page: str) -> None:
    with urllib.request.urlopen(f"{page}/events", timeout=10) as stream:
        assert next_board(stream)["processes"] == []
        empty_office.publish(purchase())
        while not (processes := next_board(stream)["processes"]):
            pass
        assert processes[0]["key"] == "purchase_approval"


def test_the_page_answers_only_under_a_local_name(page: str) -> None:
    with urllib.request.urlopen(page, timeout=10) as answer:
        assert b"Flowforge" in answer.read()
    foreign = urllib.request.Request(f"{page}/events", headers={"Host": "example.com"})
    with pytest.raises(urllib.error.HTTPError, match="400"):
        urllib.request.urlopen(foreign, timeout=10)


def test_watch_says_when_its_port_is_taken(tmp_path: Path) -> None:
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = str(taken.getsockname()[1])
        result = subprocess.run(
            [sys.executable, "-m", "flowforge", "watch", "--port", port],
            env=os.environ | environment(tmp_path / "flowforge.db"),
            capture_output=True,
            text=True,
            timeout=20,
        )
    assert result.returncode != 0
    assert port in result.stderr and "Traceback" not in result.stderr


# --- Words ---


def test_every_validation_issue_has_chinese_words() -> None:
    words = (Path(web.__file__).parent / "static/words.js").read_text("utf-8")
    assert [code for code in IssueCode if f"  {code}: " not in words] == []


def test_every_tool_has_words_in_both_languages() -> None:
    words = (Path(web.__file__).parent / "static/words.js").read_text("utf-8")
    assert [tool for tool in POLICY if words.count(f"    {tool}: [") != 2] == []


@pytest.mark.sqlite(reason="PostgreSQL refuses to store it")
def test_a_draft_that_an_earlier_version_saved_with_infinity_is_shown_and_can_be_replaced(
    empty_office: Office,
) -> None:
    definition = purchase()
    empty_office.ok("alice", "create_process", definition=definition)
    stored = json.dumps(definition).replace("5000}", "Infinity}")
    assert "Infinity" in stored
    execute(empty_office.path, f"UPDATE process_versions SET definition = '{stored}'")

    [version] = board(empty_office).processes[0].versions
    assert "amount > Infinity" in [flow.condition for flow in version.flows]
    assert [issue.code for issue in version.issues] == ["OPERATOR_TYPE_MISMATCH"]

    change = {"process_key": PURCHASE, "definition": definition}
    draft = empty_office.ok("alice", "update_process_draft", **change)
    assert draft["validation"]["valid"]
    assert board(empty_office).processes[0].versions[0].issues == []
