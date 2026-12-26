"""What another transaction commits between two statements of a call. Each test stops one call at a
chosen statement, lets the others commit there, and then lets it go on."""

import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from typing import Any

import pytest
from databases import Location
from definitions import PURCHASE, purchase
from office import Office
from sqlalchemy import Connection, Engine, event, func, select
from test_concurrency import waiting_writers

from flowforge.core.directory import UserId
from flowforge.core.errors import DomainError
from flowforge.store import (
    Store,
    StoreBusy,
    Tx,
    begin_to_use_outbox,
    is_outbox_used,
    load_directory,
    load_process,
    load_version,
)
from flowforge.store.schema import notifications, outbox
from flowforge.usecases import (
    approve_request,
    create_draft_from_published,
    create_process,
    publish_process,
    reject_request,
    remind_approvers,
    resubmit_request,
    start_process_instance,
    transfer_task,
    update_process_draft,
)

pytestmark = pytest.mark.postgres(reason="SQLite has one writer, so nothing comes in between")

FORM = {"item": "Oscilloscope", "amount": 8000}
Step = Callable[[], object]


def acting(tx: Tx, user: str, usecase: Callable[..., Any], *arguments: Any) -> Any:
    principal = load_directory(tx).principal(UserId(user))
    return usecase(tx, principal, *arguments).data


def run(office: Office, *call: Any) -> Any:
    with office.store.write() as tx:
        return acting(tx, *call)


class Uncommitted:
    """A change that is made and that nobody else can see yet."""

    def __init__(self, office: Office, *calls: tuple[Any, ...]) -> None:
        self._transaction: AbstractContextManager[Tx] = office.store.write()
        self._is_open = True
        tx = self._transaction.__enter__()
        for call in calls:
            acting(tx, *call)

    def commit(self) -> None:
        if self._is_open:
            self._is_open = False
            self._transaction.__exit__(None, None, None)


@pytest.fixture
def uncommitted() -> Iterator[Callable[..., Uncommitted]]:
    begun: list[Uncommitted] = []

    def begin(office: Office, *calls: tuple[Any, ...]) -> Uncommitted:
        begun.append(Uncommitted(office, *calls))
        return begun[-1]

    yield begin
    for one in begun:
        one.commit()


@contextmanager
def interrupted(store: Store, is_there: Callable[[str], bool], *, before: bool, step: Step) -> Any:
    """The first statement of the store that fits is where `step` runs, or else the end."""
    done = threading.Event()

    def look(conn: Connection, _cursor: Any, statement: str, *_: Any) -> None:
        if conn.engine is store._backend.writer and is_there(statement) and not done.is_set():
            done.set()
            step()

    name = "before_cursor_execute" if before else "after_cursor_execute"
    event.listen(Engine, name, look)
    try:
        yield
    finally:
        event.remove(Engine, name, look)
        if not done.is_set():
            step()


def is_lock(statement: str) -> bool:
    return "FOR NO KEY UPDATE" in statement and not is_first_look(statement)


def is_first_look(statement: str) -> bool:
    """Takes the lock only when it is free. Whoever finds nothing goes on and waits for it."""
    return "SKIP LOCKED" in statement


def is_change(statement: str) -> bool:
    return statement.startswith(("INSERT", "UPDATE", "DELETE"))


def outcome(
    path: Location, *call: Any, when_it_has_looked_for_its_lock: Step, before_it_writes: Step
) -> Any:
    """What a call in a server of its own returns, or the code of its refusal."""
    store = Store(path)
    with (
        interrupted(store, is_change, before=True, step=before_it_writes),
        interrupted(store, is_lock, before=False, step=when_it_has_looked_for_its_lock),
    ):
        try:
            with store.write() as tx:
                return acting(tx, *call)
        except DomainError as error:
            return str(error.code)


# --- The task or the request appears after the lock was looked for ---


@pytest.mark.parametrize(
    "call",
    [
        ("fiona", transfer_task, "REQ-0001-T3", "marcus"),
        ("fiona", approve_request, "REQ-0001-T3"),
        ("fiona", reject_request, "REQ-0001-T3", "Too expensive"),
    ],
    ids=lambda call: call[1].__name__,
)
def test_a_task_that_appears_during_a_call_is_not_changed_by_it(
    office: Office, path: Location, uncommitted: Callable[..., Uncommitted], call: Any
) -> None:
    office.buy()
    first, second = office.task("maya"), call[2]
    approval = uncommitted(office, ("maya", approve_request, first))

    got = outcome(
        path,
        *call,
        when_it_has_looked_for_its_lock=approval.commit,
        before_it_writes=lambda: run(office, "frank", approve_request, second),
    )

    assert got == "NOT_FOUND"
    done = office.show("dana")
    assert (done["status"], [task["acted_by"] for task in done["tasks"]]) == (
        "completed", ["maya", "frank"],
    )  # fmt: skip


def test_a_task_that_appears_before_the_call_waits_for_its_lock_is_changed_under_it(
    office: Office, path: Location, uncommitted: Callable[..., Uncommitted]
) -> None:
    office.buy()
    approval = uncommitted(office, ("maya", approve_request, office.task("maya")))
    store = Store(path)
    with interrupted(store, is_first_look, before=False, step=approval.commit):
        with store.write() as tx:
            acting(tx, "fiona", approve_request, "REQ-0001-T3")
            with pytest.raises(StoreBusy), Store(path, busy_timeout=0.05).write() as other:
                acting(other, "frank", approve_request, "REQ-0001-T3")
    assert [task["acted_by"] for task in office.show("dana")["tasks"]] == ["maya", "fiona"]


def test_a_request_that_appears_during_a_reminder_gets_none(
    office: Office, path: Location, uncommitted: Callable[..., Uncommitted]
) -> None:
    start = uncommitted(office, ("dana", start_process_instance, PURCHASE, FORM))
    got = outcome(
        path, "dana", remind_approvers, "REQ-0001", lambda: office.time,
        when_it_has_looked_for_its_lock=start.commit,
        before_it_writes=lambda: run(office, "maya", reject_request, office.task("maya"), "No"),
    )  # fmt: skip
    assert got == "NOT_FOUND"
    seen = office.show("dana")
    assert (seen["status"], seen["reminders"]) == ("returned", [])


def test_a_request_that_appears_during_a_resubmission_is_not_changed_by_it(
    office: Office, path: Location, uncommitted: Callable[..., Uncommitted]
) -> None:
    start = uncommitted(office, ("dana", start_process_instance, PURCHASE, FORM))

    def committed_and_rejected() -> None:
        start.commit()
        run(office, "maya", reject_request, office.task("maya"), "Too expensive")

    def resubmitted_and_approved() -> None:
        run(office, "dana", resubmit_request, "REQ-0001", FORM | {"amount": 6000})
        run(office, "maya", approve_request, office.task("maya"))

    got = outcome(
        path, "dana", resubmit_request, "REQ-0001", FORM | {"amount": 7000},
        when_it_has_looked_for_its_lock=committed_and_rejected,
        before_it_writes=resubmitted_and_approved,
    )  # fmt: skip
    assert got == "NOT_FOUND"
    seen = office.show("dana")
    assert (seen["round"], seen["form"]["amount"]) == (2, 6000)
    assert [task["status"] for task in seen["tasks"]] == ["rejected", "approved", "pending"]


# --- The process appears after the lock was looked for ---


def test_a_draft_that_was_published_meanwhile_is_not_written(
    empty_office: Office, path: Location, uncommitted: Callable[..., Uncommitted]
) -> None:
    office = empty_office
    creation = uncommitted(office, ("alice", create_process, purchase()))
    invalid = purchase() | {"flows": []}
    got = outcome(
        path, "alice", update_process_draft, PURCHASE, invalid,
        when_it_has_looked_for_its_lock=creation.commit,
        before_it_writes=lambda: run(office, "alice", publish_process, PURCHASE),
    )  # fmt: skip
    assert got == "NOT_FOUND"
    with office.store.read() as tx:
        version = load_version(tx, PURCHASE, 1)
    assert version.status == "published" and version.definition.flows


def test_a_draft_that_was_replaced_after_its_check_is_not_published(
    empty_office: Office, path: Location, uncommitted: Callable[..., Uncommitted]
) -> None:
    office = empty_office
    creation = uncommitted(office, ("alice", create_process, purchase()))
    invalid = purchase() | {"flows": []}
    got = outcome(
        path, "alice", publish_process, PURCHASE,
        when_it_has_looked_for_its_lock=creation.commit,
        before_it_writes=lambda: run(office, "alice", update_process_draft, PURCHASE, invalid),
    )  # fmt: skip
    assert got == "NOT_FOUND"
    with office.store.read() as tx:
        assert load_process(tx, PURCHASE).current is None


def test_two_drafts_from_one_version_end_in_a_refusal(
    empty_office: Office, path: Location, uncommitted: Callable[..., Uncommitted]
) -> None:
    office = empty_office
    creation = uncommitted(
        office, ("alice", create_process, purchase()), ("alice", publish_process, PURCHASE)
    )
    got = outcome(
        path, "alice", create_draft_from_published, PURCHASE,
        when_it_has_looked_for_its_lock=creation.commit,
        before_it_writes=lambda: run(office, "alice", create_draft_from_published, PURCHASE),
    )  # fmt: skip
    assert got == "NOT_FOUND"
    with office.store.read() as tx:
        draft = load_process(tx, PURCHASE).draft
    assert draft and draft.version_no == 2


# --- A repeated start ---


def test_a_repeated_start_answers_a_state_that_the_request_was_in(
    office: Office, path: Location
) -> None:
    start = ("dana", start_process_instance, PURCHASE, FORM | {"amount": 100}, "one-key")
    run(office, *start)
    task = office.task("maya")
    impatient = Office(path)
    impatient.store = Store(path, busy_timeout=0.1)
    waited: list[bool] = []

    def approve() -> None:
        try:
            run(impatient, "maya", approve_request, task)
            waited.append(False)
        except StoreBusy:
            waited.append(True)

    store = Store(path)
    with interrupted(
        store, lambda sql: "SELECT instances.id, instances.version_id" in sql,
        before=False, step=approve,
    ), store.write() as tx:  # fmt: skip
        seen = acting(tx, *start)

    assert seen.is_replay and seen.status == "running"
    assert [step.waiting_for for step in seen.current_nodes] == [["maya"]]
    assert [task.status for task in seen.tasks] == ["pending"] and seen.notifications == []
    assert waited == [True]


# --- The first worker starts ---


def without_a_message(tx: Tx) -> int:
    """Notifications that nobody outside will ever hear of."""
    told = tx.scalars(select(func.count()).select_from(notifications)).one()
    return told - tx.scalars(select(func.count()).select_from(outbox)).one()


def begin(path: Location) -> None:
    with Store(path).write() as tx:
        begin_to_use_outbox(tx)


def test_a_notification_that_is_committed_after_the_first_worker_began_has_a_message(
    office: Office, path: Location
) -> None:
    """Its transaction had already looked, and found that nobody was interested."""
    office.buy(100)
    store = Store(path)
    with interrupted(
        store, lambda sql: "outbox_use" in sql, before=False, step=lambda: begin(path)
    ):
        with store.write() as tx:
            acting(tx, "maya", approve_request, office.task("maya"))
    with office.store.read() as tx:
        assert without_a_message(tx) == 0


def test_the_first_worker_waits_for_a_notification_that_has_no_message(
    office: Office, path: Location, uncommitted: Callable[..., Uncommitted]
) -> None:
    """Or it would say that it had begun, and then one without a message would be committed."""
    office.buy(100)
    approval = uncommitted(office, ("maya", approve_request, office.task("maya")))
    with ThreadPoolExecutor(1) as pool:
        beginning = pool.submit(begin, path)
        deadline = time.monotonic() + 5
        while not waiting_writers(office):
            assert not beginning.done() and time.monotonic() < deadline
            time.sleep(0.01)
        approval.commit()
        beginning.result(10)
    with office.store.read() as tx:
        assert without_a_message(tx) == 1 and is_outbox_used(tx)
