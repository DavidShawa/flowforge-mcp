"""The format of the audit detail. Rows are never rewritten, so old ones must stay readable."""

import json
from pathlib import Path
from typing import Any, get_args

import pytest
from databases import execute
from definitions import PURCHASE
from office import Office

from flowforge.audit_detail import EVENTS, AuditDetail, Change, read_detail, write_detail
from flowforge.core.directory import UserId
from flowforge.core.state import (
    Event,
    FlowTaken,
    InstanceCompleted,
    InstanceRerouted,
    InstanceResubmitted,
    InstanceReturned,
    Notified,
    TaskApproved,
    TaskCancelled,
    TaskCreated,
    TaskId,
    TaskRejected,
    TaskTransferred,
    TokensJoined,
)
from flowforge.web.board import read_board

# By the commit or feature that wrote them: one real detail for every shape its database had.
OLD: dict[str, list[dict[str, Any]]] = json.loads(
    (Path(__file__).parent / "audit_details.json").read_text("utf-8")
)
T1, T2 = TaskId("REQ-0001-T1"), TaskId("REQ-0001-T2")
ANN, BEN = UserId("ann"), UserId("ben")

# These names are in every database. If one has to change, `read_detail` must still take the old.
PINNED: list[tuple[Event, dict[str, Any]]] = [
    (
        FlowTaken("f", "a", "b"),
        {"type": "FlowTaken", "flow_id": "f", "source": "a", "target": "b"},
    ),
    (TokensJoined("a"), {"type": "TokensJoined", "node_id": "a"}),
    (
        TaskCreated(T1, "a", frozenset({BEN, ANN})),
        {"type": "TaskCreated", "task_id": T1, "node_id": "a", "candidates": ["ann", "ben"]},
    ),
    (
        TaskApproved(T1, "a", ANN),
        {"type": "TaskApproved", "task_id": T1, "node_id": "a", "actor": "ann"},
    ),
    (
        TaskRejected(T1, "a", ANN),
        {"type": "TaskRejected", "task_id": T1, "node_id": "a", "actor": "ann"},
    ),
    (
        TaskCancelled(T2, "a", T1),
        {"type": "TaskCancelled", "task_id": T2, "node_id": "a", "cancelled_by": T1},
    ),
    (
        TaskTransferred(T1, "a", ANN, BEN),
        {
            "type": "TaskTransferred",
            "task_id": T1,
            "node_id": "a",
            "actor": "ann",
            "receiver": "ben",
        },
    ),
    (
        Notified("a", frozenset({BEN, ANN})),
        {"type": "Notified", "node_id": "a", "recipients": ["ann", "ben"]},
    ),
    (InstanceReturned(), {"type": "InstanceReturned"}),
    (
        InstanceResubmitted(2, {"n": 1, "ok": True}, {"n": 1.5, "s": "x"}),
        {
            "type": "InstanceResubmitted",
            "round": 2,
            "before": {"n": 1, "ok": True},
            "after": {"n": 1.5, "s": "x"},
        },
    ),
    (
        InstanceRerouted(frozenset({"n", "b"})),
        {"type": "InstanceRerouted", "changed_fields": ["b", "n"]},
    ),
    (InstanceCompleted(), {"type": "InstanceCompleted"}),
]


@pytest.mark.parametrize(("event", "stored"), PINNED, ids=EVENTS)
def test_an_event_is_stored_under_these_names(event: Event, stored: dict[str, Any]) -> None:
    written = write_detail(AuditDetail(events=[event]))
    assert json.dumps(written) == json.dumps({"events": [stored]})
    assert read_detail(json.loads(json.dumps(written))).events == [event]


def test_every_event_of_the_engine_is_pinned() -> None:
    assert [type(event) for event, _ in PINNED] == list(EVENTS.values())
    assert set(EVENTS.values()) == set(get_args(Event))


@pytest.mark.parametrize("commit", OLD)
def test_what_an_older_version_stored_is_read_whole(commit: str) -> None:
    """A key that is no longer read would be missing after writing the detail again."""
    for stored in OLD[commit]:
        assert json.dumps(write_detail(read_detail(stored))) == json.dumps(stored)


def test_the_old_details_have_every_key_and_every_event_that_was_ever_stored() -> None:
    details = [detail for stored in OLD.values() for detail in stored]
    assert {key for detail in details for key in detail} == AuditDetail.model_fields.keys()
    events = {event["type"] for detail in details for event in detail.get("events", [])}
    assert events == EVENTS.keys()


def test_an_old_detail_says_what_happened() -> None:
    [approval] = [d for d in OLD["324f234"] if d.get("comment") == "Needed"]
    detail = read_detail(approval)
    assert (detail.task_id, detail.version_no, detail.process_key) == ("REQ-0001-T2", 1, PURCHASE)
    assert detail.events[:2] == [
        TaskApproved(TaskId("REQ-0001-T2"), "manager_approval", UserId("maya")),
        FlowTaken("to_check", "manager_approval", "amount_check"),
    ]
    [resubmission] = [d for d in OLD["69e422b"] if "changes" in d]
    assert read_detail(resubmission).changes == {
        "amount": Change(before=8000, after=7000.5),
        "justification": Change(before=None, after="ok"),
    }


def test_a_call_that_recorded_nothing_reads_as_an_empty_detail() -> None:
    assert read_detail(None) == read_detail({}) == AuditDetail()
    assert write_detail(AuditDetail()) == {}


def test_what_another_version_added_is_skipped_by_the_page_and_shown_by_the_audit_log(
    office: Office,
) -> None:
    office.buy()
    office.approve("maya", comment="Needed")
    row = "WHERE tool = 'approve_request'"
    with office.store.read() as tx:
        before = read_board(tx)
    execute(
        office.path,
        f"UPDATE audit_log SET detail = json_set(detail, '$.mood', 'good') {row}",
        """UPDATE audit_log SET detail = json_insert(
            detail, '$.events[#]', json('{"type": "TaskEscalated", "task_id": "T"}')) """
        + row,
    )
    with office.store.read() as tx:
        assert read_board(tx) == before
    [shown] = office.ok("alice", "get_audit_log", tool="approve_request")["rows"]
    assert shown["detail"]["mood"] == "good"
    assert shown["detail"]["events"][-1] == {"type": "TaskEscalated", "task_id": "T"}


@pytest.mark.parametrize(
    "damage",
    [
        """json_set(detail, '$.filters', json('{"limit": 5}'))""",
        "json_remove(detail, '$.events[0].node_id')",
        "json_set(detail, '$.version_status', 'archived')",
        "json_set(detail, '$.events', json('null'))",
        "json_set(detail, '$.events', json('[7]'))",
    ],
)
def test_a_row_that_cannot_be_read_does_not_stop_the_page_or_the_comment_help(
    office: Office, damage: str
) -> None:
    office.buy()
    office.approve("maya", comment="Needed")
    second = office.buy()
    execute(office.path, f"UPDATE audit_log SET detail = {damage} WHERE tool = 'approve_request'")
    with office.store.read() as tx:
        shown = read_board(tx)
    assert {request.id for request in shown.requests} >= {second}
    [task] = office.ok("maya", "list_pending_approvals")["items"]
    assert office.ok("maya", "get_comment_context", task_id=task["task_id"])["task_id"]


def test_the_readable_part_of_a_damaged_detail_is_kept() -> None:
    stored = {"task_id": "REQ-0001-T2", "filters": {"limit": 5}, "events": [{"type": "Notified"}]}
    assert read_detail(stored) == AuditDetail(task_id="REQ-0001-T2")
