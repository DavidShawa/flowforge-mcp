import json
import os
import socket
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from flowforge import usecases, web
from flowforge.core.definition import ProcessDefinition
from flowforge.core.directory import Principal, UserId
from flowforge.core.errors import ErrorCode
from flowforge.core.validation import IssueCode
from flowforge.examples import load_example
from flowforge.policy import POLICY
from flowforge.server import App, _audit_entry
from flowforge.store import Store, insert_audit, insert_process, load_directory
from flowforge.web.board import Board, read_board
from flowforge.web.layout import layout


@pytest.fixture
def store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "flowforge.db")
    store.initialize()
    return store


def call(store: Store, user_id: str, tool: str, **arguments: Any) -> Any:
    """What the server does for one call that needs no confirmation: the change and its row."""
    with store.write() as tx:
        user = load_directory(tx).users[UserId(user_id)]
        principal = Principal(user.id, user.roles, user.department_id)
        now = App(store, principal).now()
        done = getattr(usecases, tool)(tx, principal, **arguments)
        insert_audit(tx, _audit_entry(now, principal, tool, arguments, done))
    return done.data


def publish(store: Store, name: str) -> None:
    call(store, "alice", "create_process", definition=load_example(name))
    call(store, "alice", "publish_process", process_key=name)


def board(store: Store) -> Board:
    with store.read() as tx:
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


def test_an_empty_database_gives_an_empty_board(store: Store) -> None:
    empty = board(store)
    assert (empty.processes, empty.requests, empty.activity) == ([], [], [])
    assert len(empty.people) == 10


def test_a_request_shows_its_route_and_who_was_told(store: Store) -> None:
    publish(store, "purchase_approval")
    form = {"item": "Oscilloscope", "amount": 8000}
    request = call(
        store, "dana", "start_process_instance", process_key="purchase_approval", form=form
    )
    call(store, "maya", "approve_request", task_id=request.tasks[0].task_id, comment="For the lab")

    [shown] = board(store).requests
    assert shown.taken == ["to_manager", "to_check", "to_finance"]
    assert shown.at == ["finance_review"]
    assert [(task.status, task.acted_by) for task in shown.tasks] == [
        ("approved", "maya"),
        ("pending", None),
    ]
    newest = board(store).activity[0]
    assert newest.route == ["to_check", "to_finance"]
    assert (newest.request_id, newest.comment) == ("REQ-0001", "For the lab")

    call(store, "frank", "approve_request", task_id=shown.tasks[1].id)
    [shown] = board(store).requests
    assert (shown.status, shown.at) == ("completed", [])
    assert shown.notified == {"notify_office": ["olivia"]}


def test_a_join_keeps_the_copy_that_arrived_first(store: Store) -> None:
    publish(store, "equipment_request")
    form = {"equipment": "laptop", "estimated_cost": 1800}
    request = call(
        store, "dana", "start_process_instance", process_key="equipment_request", form=form
    )
    task = next(task for task in request.tasks if task.node_id == "it_review")
    call(store, "ines", "approve_request", task_id=task.task_id)
    assert sorted(board(store).requests[0].at) == ["finance_review", "merge"]


def countersigned(store: Store) -> str:
    """A request that fiona has approved and that still needs frank."""
    definition = load_example("purchase_approval")
    [finance] = [node for node in definition["nodes"] if node["id"] == "finance_review"]
    finance["completion"] = "all"
    call(store, "alice", "create_process", definition=definition)
    call(store, "alice", "publish_process", process_key="purchase_approval")
    form = {"item": "Oscilloscope", "amount": 8000}
    call(store, "dana", "start_process_instance", process_key="purchase_approval", form=form)
    decide(store, "maya", "approve_request")
    decide(store, "fiona", "approve_request")
    return "REQ-0001"


def decide(store: Store, user_id: str, tool: str, **arguments: Any) -> None:
    """Acts on the first task that waits for this person."""
    waiting = call(store, user_id, "list_pending_approvals").items
    call(store, user_id, tool, task_id=waiting[0].task_id, **arguments)


def at_finance(store: Store) -> list[tuple[int, str, list[str], str | None]]:
    [request] = board(store).requests
    return [
        (task.round, task.status, task.candidates, task.acted_by)
        for task in request.tasks
        if task.node_id == "finance_review"
    ]


def test_a_countersigned_step_shows_who_has_approved_and_who_is_awaited(store: Store) -> None:
    countersigned(store)
    [version] = board(store).processes[0].versions
    assert {node.id: node.completion for node in version.nodes if node.completion} == {
        "manager_approval": "any",
        "finance_review": "all",
    }
    assert at_finance(store) == [
        (1, "approved", ["fiona"], "fiona"),
        (1, "pending", ["frank"], None),
    ]


def test_a_rejected_request_shows_who_sent_it_back_and_why(store: Store) -> None:
    countersigned(store)
    assert board(store).requests[0].returned_by is None

    decide(store, "frank", "reject_request", comment="Rent one instead")
    [request] = board(store).requests
    assert (request.status, request.round, request.at) == ("returned", 1, ["finance_review"])
    [rejected] = [task for task in request.tasks if task.id == request.returned_by]
    assert (rejected.node_id, rejected.status) == ("finance_review", "rejected")
    assert (rejected.acted_by, rejected.comment) == ("frank", "Rent one instead")
    newest = board(store).activity[0]
    assert (newest.tool, newest.request_id, newest.comment, newest.changes, newest.route) == (
        "reject_request",
        "REQ-0001",
        "Rent one instead",
        None,
        [],
    )


def test_a_cancelled_task_names_the_rejection_that_cancelled_it(store: Store) -> None:
    publish(store, "equipment_request")
    form = {"equipment": "laptop", "estimated_cost": 1800}
    call(store, "dana", "start_process_instance", process_key="equipment_request", form=form)
    decide(store, "ines", "reject_request", comment="Pick a monitor")
    [request] = board(store).requests
    assert request.returned_by is not None
    assert {task.node_id: (task.status, task.cancelled_by) for task in request.tasks} == {
        "it_review": ("rejected", None),
        "finance_review": ("cancelled", request.returned_by),
    }


def test_a_resubmission_starts_a_round_and_shows_what_changed(store: Store) -> None:
    request_id = countersigned(store)
    decide(store, "frank", "reject_request", comment="Rent one instead")
    form = {"item": "Oscilloscope", "amount": 6000, "justification": "Rented"}
    call(store, "dana", "resubmit_request", instance_id=request_id, form=form)

    [request] = board(store).requests
    assert (request.status, request.round, request.returned_by) == ("running", 2, None)
    assert request.form == form
    assert at_finance(store) == [
        (1, "approved", ["fiona"], "fiona"),
        (1, "rejected", ["frank"], "frank"),
        (2, "pending", ["frank"], None),
    ]
    newest = board(store).activity[0]
    assert newest.tool == "resubmit_request" and newest.changes is not None
    assert {name: (c.before, c.after) for name, c in newest.changes.items()} == {
        "amount": (8000, 6000),
        "justification": (None, "Rented"),
    }

    decide(store, "frank", "reject_request", comment="Still too much")
    call(store, "dana", "resubmit_request", instance_id=request_id, form=form)
    assert board(store).requests[0].round == 3
    assert board(store).activity[0].changes == {}


def test_a_transferred_task_shows_its_new_holder_and_the_note(store: Store) -> None:
    countersigned(store)
    decide(store, "frank", "transfer_task", to_user_id="ines", comment="You know them")
    assert at_finance(store)[1] == (1, "pending", ["ines"], None)
    newest = board(store).activity[0]
    assert (newest.tool, newest.request_id, newest.comment, newest.route, newest.lookup) == (
        "transfer_task",
        "REQ-0001",
        "You know them",
        [],
        False,
    )
    assert newest.to == ["ines"]


def transfers(
    store: Store, round_: int, kind: str = "transfers"
) -> list[tuple[str, str, str | None]]:
    """From whom, to whom and the note, for every task of this round."""
    [request] = board(store).requests
    return [
        (transfer.from_user_id, transfer.to_user_id, transfer.comment)
        for task in request.tasks
        if task.round == round_
        for transfer in getattr(task, kind)
    ]


def test_a_task_keeps_its_own_transfers_apart_from_those_before_a_resubmission(
    store: Store,
) -> None:
    request_id = countersigned(store)
    assert transfers(store, 1) == []
    decide(store, "frank", "transfer_task", to_user_id="ines", comment="You know them")
    decide(store, "ines", "transfer_task", to_user_id="ivan")
    passed_on = [("frank", "ines", "You know them"), ("ines", "ivan", None)]
    assert transfers(store, 1) == passed_on

    decide(store, "ivan", "reject_request", comment="Rent one instead")
    form = {"item": "Oscilloscope", "amount": 6000}
    call(store, "dana", "resubmit_request", instance_id=request_id, form=form)
    assert transfers(store, 2) == []
    assert transfers(store, 2, "inherited_transfers") == passed_on

    decide(store, "ivan", "transfer_task", to_user_id="ines", comment="You know them")
    assert transfers(store, 2) == [("ivan", "ines", "You know them")]
    assert transfers(store, 2, "inherited_transfers") == passed_on


def test_a_request_shows_when_its_approvers_were_reminded(store: Store) -> None:
    request_id = countersigned(store)
    assert board(store).requests[0].reminders == []
    times = [datetime(2026, 12, 21, hour, tzinfo=UTC) for hour in (9, 15)]
    for time in times:
        call(store, "dana", "remind_approvers", instance_id=request_id, now=lambda at=time: at)

    [request] = board(store).requests
    assert [(r.reminded_at, r.recipients) for r in request.reminders] == [
        (times[0], ["frank"]),
        (times[1], ["frank"]),
    ]
    newest = board(store).activity[0]
    assert (newest.tool, newest.request_id, newest.to, newest.lookup) == (
        "remind_approvers",
        request_id,
        ["frank"],
        False,
    )


def test_a_repeated_start_is_told_from_the_first_one(store: Store) -> None:
    publish(store, "purchase_approval")
    form = {"item": "Oscilloscope", "amount": 8000}
    for _ in range(2):
        call(
            store,
            "dana",
            "start_process_instance",
            process_key="purchase_approval",
            form=form,
            idempotency_key="osc-1",
        )
    now = board(store)
    assert [request.id for request in now.requests] == ["REQ-0001"]
    again, first = now.activity[:2]
    assert [(e.tool, e.request_id, e.outcome) for e in (again, first)] == [
        ("start_process_instance", "REQ-0001", "ok")
    ] * 2
    assert (first.is_replay, first.route) == (False, ["to_manager"])
    assert (again.is_replay, again.route) == (True, [])


def test_a_dry_run_belongs_to_its_process_and_moves_no_request(store: Store) -> None:
    countersigned(store)
    before = board(store).requests
    form = {"item": "Oscilloscope", "amount": 8000}
    call(store, "dana", "simulate_request", process_key="purchase_approval", form=form)
    assert board(store).requests == before
    newest = board(store).activity[0]
    assert (newest.process_key, newest.version_no, newest.request_id, newest.route) == (
        "purchase_approval",
        1,
        None,
        [],
    )


def test_a_form_field_shows_its_smallest_value(store: Store) -> None:
    publish(store, "purchase_approval")
    [version] = board(store).processes[0].versions
    assert {field.name: field.min for field in version.form} == {
        "item": None,
        "amount": 0.01,
        "justification": None,
    }


def test_every_version_is_shown_and_only_drafts_have_issues(store: Store) -> None:
    publish(store, "purchase_approval")
    call(store, "alice", "create_draft_from_published", process_key="purchase_approval")
    definition = load_example("purchase_approval")
    definition["flows"][2]["condition"]["field"] = "total"
    call(
        store,
        "alice",
        "update_process_draft",
        process_key="purchase_approval",
        definition=definition,
    )
    [process] = board(store).processes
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


def test_a_draft_with_repeated_ids_and_loose_ends_is_drawn(store: Store) -> None:
    definition = load_example("purchase_approval")
    definition["nodes"].append(definition["nodes"][1])
    definition["flows"].append({"id": "loose", "source": "done", "target": "nowhere"})
    with store.write() as tx:
        insert_process(tx, ProcessDefinition.model_validate(definition))
    [version] = board(store).processes[0].versions
    assert len(version.nodes) == 6 and "loose" not in [flow.id for flow in version.flows]
    assert {issue.code for issue in version.issues} >= {"DUPLICATE_ID", "DANGLING_FLOW"}


def test_a_refused_approval_belongs_to_its_request(store: Store) -> None:
    with store.write() as tx:
        user = load_directory(tx).users[UserId("ines")]
        principal = Principal(user.id, user.roles, user.department_id)
        refusal = usecases.DomainError(ErrorCode.NOT_ASSIGNEE, "No.")
        arguments = {"task_id": "REQ-0007-T3"}
        now = App(store, principal).now()
        insert_audit(tx, _audit_entry(now, principal, "approve_request", arguments, refusal))
    [entry] = board(store).activity
    assert (entry.request_id, entry.task_id, entry.outcome, entry.error_code) == (
        "REQ-0007",
        "REQ-0007-T3",
        "denied",
        "NOT_ASSIGNEE",
    )


# --- The page and its stream, from a real process ---


@pytest.fixture
def page(store: Store, tmp_path: Path) -> Iterator[str]:
    process = subprocess.Popen(
        [sys.executable, "-m", "flowforge", "watch", "--port", "0"],
        env=os.environ | {"FLOWFORGE_DB": str(tmp_path / "flowforge.db")},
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


def test_a_change_by_another_process_reaches_an_open_page(store: Store, page: str) -> None:
    with urllib.request.urlopen(f"{page}/events", timeout=10) as stream:
        assert next_board(stream)["processes"] == []
        publish(store, "purchase_approval")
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
            env=os.environ | {"FLOWFORGE_DB": str(tmp_path / "flowforge.db")},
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


def test_a_draft_that_an_earlier_version_saved_with_infinity_is_shown_and_can_be_replaced(
    store: Store, tmp_path: Path
) -> None:
    definition = load_example("purchase_approval")
    call(store, "alice", "create_process", definition=definition)
    stored = json.dumps(definition).replace("5000}", "Infinity}")
    assert "Infinity" in stored
    with closing(sqlite3.connect(tmp_path / "flowforge.db")) as conn, conn:
        conn.execute("UPDATE process_versions SET definition = ?", (stored,))

    [version] = board(store).processes[0].versions
    assert "amount > Infinity" in [flow.condition for flow in version.flows]
    assert [issue.code for issue in version.issues] == ["OPERATOR_TYPE_MISMATCH"]

    draft = call(
        store,
        "alice",
        "update_process_draft",
        process_key="purchase_approval",
        definition=definition,
    )
    assert draft.validation.valid
    assert board(store).processes[0].versions[0].issues == []
