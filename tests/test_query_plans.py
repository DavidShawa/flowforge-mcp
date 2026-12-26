"""No call that people repeat all day reads a whole table that grows with the requests."""

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from definitions import PURCHASE
from office import Office
from sqlalchemy import Engine, event

from flowforge import usecases
from flowforge.__main__ import find_principal
from flowforge.core.directory import UserId
from flowforge.core.state import InstanceId
from flowforge.store import Store, claim_delivery, newest_place, verify_instances, visibility
from flowforge.store.schema import metadata
from flowforge.usecases.changes import changes_after
from flowforge.web.board import read_requests
from flowforge.web.pipeline import read_calls
from flowforge.web.telemetry import LoadMeter

GROWING = (
    "instances|instance_texts|instance_routes|tokens|tasks|task_candidates|task_handovers|"
    "notifications|outbox|reminders|reminder_recipients|idempotency_keys|audit_log|audit_log_stats"
)
SCAN = re.compile(rf"SCAN ({GROWING})\b")


pytestmark = pytest.mark.sqlite(reason="it reads the plans of SQLite")


@pytest.fixture
def busy(countersigned: Office) -> Office:
    """REQ-0001 by dana waits for fiona and frank, and three more for maya."""
    for _ in range(3):
        countersigned.buy()
    return countersigned


@contextmanager
def statements() -> Iterator[list[tuple[str, Any]]]:
    seen: list[tuple[str, Any]] = []

    def note(_conn: Any, _cursor: Any, sql: str, parameters: Any, *_: Any) -> None:
        seen.append((sql, parameters))

    event.listen(Engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(Engine, "before_cursor_execute", note)


def plans(store: Store, call: Callable[[], object]) -> list[tuple[str, list[str]]]:
    """Every statement that the call ran, with its plan. A plan does not depend on the number of
    rows, because the product never runs ANALYZE."""
    with statements() as seen:
        call()
    with store.read() as tx:
        return [
            (
                sql,
                [
                    row[3]
                    for row in tx.connection().exec_driver_sql(
                        f"EXPLAIN QUERY PLAN {sql}", parameters
                    )
                ],
            )
            for sql, parameters in seen
            # An INSERT shows a scan for its foreign keys. It only runs while one is violated.
            if sql.startswith(("SELECT", "WITH", "UPDATE", "DELETE"))
        ]


def scans(plan: tuple[str, list[str]]) -> bool:
    sql, steps = plan
    # The newest rows are read from the end of an index or of the log, and the reading stops there.
    stops = "LIMIT" in sql and "WHERE" not in sql and not any("TEMP B-TREE" in s for s in steps)
    return not stops and any(SCAN.match(step) for step in steps)


def look(user: str, tool: str, /, **arguments: Any) -> Callable[[Office], object]:
    return lambda office: office.ok(user, tool, **arguments)


def search(user: str, **arguments: Any) -> Callable[[Office], object]:
    return look(user, "search_requests", **arguments)


def log(user: str, **arguments: Any) -> Callable[[Office], object]:
    return look(user, "get_audit_log", **arguments)


def resource(usecase: Callable[..., object], user: str, *arguments: Any) -> Callable[[Office], Any]:
    def call(office: Office) -> object:
        principal = find_principal(office.store, UserId(user))
        with office.store.read() as tx:
            return usecase(tx, principal, *arguments)

    return call


def changes(office: Office) -> object:
    with office.store.read() as tx:
        return changes_after(tx, newest_place(tx))


def claim(office: Office) -> object:
    now = datetime.now(UTC)
    with office.store.write() as tx:
        return claim_delivery(tx, now, now + timedelta(minutes=1))


def verify(office: Office) -> object:
    with office.store.read() as tx:
        return verify_instances(tx, [InstanceId("REQ-0001")])


FORM = {"item": "Oscilloscope", "amount": 8000}
CALLS: dict[str, Callable[[Office], object]] = {
    "pending": look("fiona", "list_pending_approvals"),
    "pending, next": look("fiona", "list_pending_approvals", after="REQ-0001-T3"),
    "pending, of an applicant": look("fiona", "list_pending_approvals", applicant="dana"),
    "pending, of a process": look("fiona", "list_pending_approvals", process_key=PURCHASE),
    "instance": look("dana", "get_instance", instance_id="REQ-0001"),
    "instance, by a candidate": look("fiona", "get_instance", instance_id="REQ-0001"),
    "search": search("fiona", text="scope"),
    "search, next": search("fiona", involvement="waiting_for_me", after="REQ-0001"),
    "search, own": search("dana", involvement="started_by_me"),
    "search, waiting": search("fiona", involvement="waiting_for_me"),
    "search, acted on": search("maya", involvement="acted_on_by_me"),
    "search, of a process": search("dana", process_key="purchase_approval"),
    "search, running": search("dana", status="running"),
    "search, completed": search("dana", status="completed"),
    "search, running, admin": search("alice", status="running"),
    "log of a request": log("dana", instance_id="REQ-0001"),
    "log of a request, by tool": log("dana", instance_id="REQ-0001", tool="get_instance"),
    "log of a request, by outcome": log("dana", instance_id="REQ-0001", outcome="denied"),
    "log of a request, by actor": log("dana", instance_id="REQ-0001", actor="maya"),
    "timeline": resource(usecases.get_timeline, "dana", "REQ-0001"),
    "inbox": resource(usecases.get_inbox, "fiona", "fiona"),
    "completion": resource(usecases.complete, "fiona", "instance_id", "REQ-", {}),
    "changes to tell about": changes,
    "verify one request": verify,
    "claim of a delivery": claim,
    "log of a person": log("alice", actor="dana"),
    "log of refused calls": log("alice", outcome="denied"),
    "start": look(
        "dana", "start_process_instance", process_key="purchase_approval", form=FORM,
        idempotency_key="k1",
    ),
    "approve": lambda office: office.approve("maya", "REQ-0002"),
    "reject": lambda office: office.reject("maya", "Too expensive", "REQ-0003"),
    "transfer": lambda office: office.transfer("maya", "marcus", "REQ-0004"),
    "remind": look("dana", "remind_approvers", instance_id="REQ-0002"),
}  # fmt: skip


@pytest.mark.parametrize("name", CALLS)
def test_a_call_does_not_read_a_whole_table(busy: Office, name: str) -> None:
    seen = plans(busy.store, lambda: CALLS[name](busy))
    assert seen
    assert [plan for plan in seen if scans(plan)] == []


@pytest.mark.parametrize("name", ["pending", "search", "live page"])
def test_a_list_takes_as_many_statements_for_one_request_as_for_many(
    countersigned: Office, name: str
) -> None:
    def live_page(office: Office) -> None:
        with office.store.read() as tx:
            read_requests(tx)

    call = live_page if name == "live page" else CALLS[name]

    def count() -> int:
        with statements() as seen:
            call(countersigned)
        return len(seen)

    count()  # the first call also builds the server
    one = count()
    for number in range(2, 5):
        countersigned.buy()
        countersigned.approve("maya", f"REQ-000{number}")
        countersigned.ok("dana", "remind_approvers", instance_id=f"REQ-000{number}")
    assert len(countersigned.pending("fiona")) == 4
    assert count() == one


def test_a_search_is_continued_with_one_more_look(busy: Office) -> None:
    """It asks whether the user may see the request to continue after, and does not load it."""

    def count(name: str) -> int:
        with statements() as seen:
            CALLS[name](busy)
        return len(seen)

    count("search, waiting")  # the first call also builds the server
    assert count("search, next") == count("search, waiting") + 1


def test_a_look_at_a_table_without_an_index_is_noticed(busy: Office) -> None:
    [index] = [i for i in metadata.tables["tasks"].indexes if i.name == "tasks_by_instance"]
    with busy.store.write() as tx:
        index.drop(tx.connection())
    seen = plans(busy.store, lambda: CALLS["pending"](busy))
    assert any(scans(plan) for plan in seen)


def test_every_index_is_there_for_a_call(busy: Office) -> None:
    used = " ".join(
        step
        for call in CALLS.values()
        for _, steps in plans(busy.store, lambda call=call: call(busy))  # type: ignore[misc]
        for step in steps
    )
    names = {str(index.name) for table in metadata.tables.values() for index in table.indexes}
    assert {name for name in names if not re.search(rf"\b{name}\b", used)} == set()


@pytest.mark.parametrize(
    ("name", "best"),
    [
        ("log of a request, by tool", "audit_log_by_target"),
        ("log of a request, by outcome", "audit_log_by_target"),
        ("log of a request, by actor", "audit_log_by_target"),
        ("instance, by a candidate", "tasks_by_instance"),
    ],
)
def test_the_index_with_the_fewest_rows_is_chosen(busy: Office, name: str, best: str) -> None:
    """Without statistics, SQLite could as well look up every row of a person or an outcome."""
    seen = [steps for _, steps in plans(busy.store, lambda: CALLS[name](busy))]
    found = " ".join(step for steps in seen for step in steps)
    assert best in found
    others = {"audit_log_by_actor", "audit_log_not_ok", "task_candidates_by_user"}
    assert {other for other in others if other in found} == set()


def log_of_earlier_decisions(busy: Office) -> list[str]:
    """How the audit log is read to find them."""
    task_id = busy.task("maya", "REQ-0002")
    seen = plans(busy.store, lambda: busy.ok("maya", "get_comment_context", task_id=task_id))
    [steps] = [steps for sql, steps in seen if "FROM audit_log JOIN" in sql]
    return steps


def test_many_earlier_decisions_are_read_from_the_newest_on(
    busy: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The log is read until there are enough of them. Sorting would need every row first."""
    monkeypatch.setattr(visibility, "FEW", 0)
    steps = log_of_earlier_decisions(busy)
    assert steps[0] == "SCAN audit_log"
    assert not any("ORDER BY" in step for step in steps)


def test_few_earlier_decisions_are_looked_up_by_their_requests(busy: Office) -> None:
    """There may be fewer than wanted, and then the search for more would read the whole log."""
    steps = log_of_earlier_decisions(busy)
    assert "SEARCH audit_log USING INDEX audit_log_by_target (target_id=?)" in steps


@pytest.mark.parametrize("name", [name for name in CALLS if name.startswith("pending")])
def test_the_pending_list_starts_with_what_is_pending(busy: Office, name: str) -> None:
    """And not with every task that the person ever had, or every request of an applicant."""
    seen = plans(busy.store, lambda: CALLS[name](busy))
    [steps] = [steps for sql, steps in seen if "FROM waiting" in sql]
    assert "SEARCH tasks USING INDEX tasks_pending (status=?)" in steps
    [candidates] = [step for step in steps if step.startswith("SEARCH task_candidates USING")]
    assert candidates.endswith("(task_id=? AND user_id=?)")
    assert not any("instances_by_applicant" in step for step in steps)


def test_only_a_text_search_by_an_admin_reads_the_text_of_every_request(busy: Office) -> None:
    """An index cannot find a text that starts anywhere in a value."""
    seen = plans(busy.store, lambda: search("alice", text="scope")(busy))
    whole = [step for plan in seen if scans(plan) for step in plan[1] if SCAN.match(step)]
    assert whole == ["SCAN instance_texts"]


def test_a_search_goes_through_its_matches_once(busy: Office) -> None:
    """Each of them is looked up in several tables, and the count should not do that again."""
    seen = plans(busy.store, lambda: CALLS["search"](busy))
    [steps] = [steps for sql, steps in seen if "FROM matches" in sql]
    assert sum(step.startswith("SEARCH instance_texts") for step in steps) == 1


def test_the_live_page_reads_only_its_newest_requests(busy: Office) -> None:
    def board() -> None:
        with busy.store.read() as tx:
            read_requests(tx)

    whole = [sql for sql, steps in plans(busy.store, board) if scans((sql, steps))]
    assert [" ".join(sql.split()) for sql in whole] == [
        "SELECT count(*) AS count_1 FROM instances"  # from an index, in 0.1 ms for 100,000
    ]


def test_the_pipeline_reads_only_its_newest_calls(busy: Office) -> None:
    def pipeline() -> None:
        with busy.store.read() as tx:
            assert len(read_calls(tx, 2)) == 2

    [(sql, steps)] = plans(busy.store, pipeline)
    assert "LIMIT" in sql
    # From the end of the log, without sorting it, and then one look-up for each row.
    assert steps == [
        "SCAN audit_log",
        "SEARCH audit_log_stats USING INTEGER PRIMARY KEY (rowid=?) LEFT-JOIN",
    ]


@pytest.mark.parametrize("name", ["first look", "update"])
def test_the_load_is_read_from_the_end_of_the_log(busy: Office, name: str) -> None:
    meter = LoadMeter(busy.store, now=lambda: busy.time)
    if name == "update":
        meter.read()
        busy.time += timedelta(seconds=1)
        busy.buy()
        busy.time += timedelta(seconds=1)
    seen = plans(busy.store, meter.read)
    counts = [sql for sql, steps in seen if scans((sql, steps))]
    assert [" ".join(sql.split()) for sql in counts] == [
        "SELECT count(*) AS count_1 FROM instances"  # from an index, in 0.1 ms for 100,000
    ]
    [(sql, steps)] = [plan for plan in seen if "audit_log_stats" in plan[0]]
    assert "LIMIT" in sql
    # From the end, without sorting, up to the last call that was read or the start of the minute.
    assert steps == [
        "SEARCH audit_log USING INTEGER PRIMARY KEY (rowid>?)",
        "SEARCH audit_log_stats USING INTEGER PRIMARY KEY (rowid=?) LEFT-JOIN",
    ]
