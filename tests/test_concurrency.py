"""Many callers at the same moment. The tests hold a lock until all of them wait, so that every run
is as tight as the worst one."""

import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from databases import Location, connected, dump, held
from definitions import PURCHASE, purchase
from office import Office
from sqlalchemy import select

from flowforge.core.directory import UserId
from flowforge.core.errors import DomainError
from flowforge.core.state import InstanceId, Notified
from flowforge.store import (
    ClientRecord,
    SignInRecord,
    SignInToken,
    Store,
    StoreBusy,
    claim_delivery,
    insert_client,
    insert_sign_in,
    insert_tokens,
    list_audit,
    load_directory,
    lock_instance,
    mark_token_used,
)
from flowforge.store.outbox import insert_delivery
from flowforge.store.schema import instances
from flowforge.usecases import (
    approve_request,
    create_process,
    publish_process,
    reject_request,
    start_process_instance,
    transfer_task,
)

NOON = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
FORM = {"item": "Oscilloscope", "amount": 8000}
THREADS = 40  # as many as a server has for its calls


def waiting_writers(office: Office) -> int:
    if isinstance(office.path, Path):
        turns = office.store._backend._turns  # type: ignore[attr-defined]
        return len(turns._waiting) + (turns._current is not None)
    with connected(office.path) as conn:
        [[waiting]] = conn.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
            "AND application_name = current_setting('application_name')"
        ).fetchall()
        return int(waiting)


def at_once(office: Office, calls: Sequence[Callable[[], Any]]) -> list[Any]:
    """What each call returned or raised, when as many as fit had to wait for the same lock."""
    # The first one waits until the last one has come. That can take long on a slow machine.
    office.store = Store(office.path, busy_timeout=60)

    def outcome(call: Callable[[], Any]) -> Any:
        try:
            return call()
        except (DomainError, StoreBusy) as error:
            return error

    together = min(len(calls), THREADS)
    with ThreadPoolExecutor(together) as pool:
        with held(office.path):
            running = [pool.submit(outcome, call) for call in calls]
            deadline = time.monotonic() + 30
            while waiting_writers(office) < together:
                assert time.monotonic() < deadline, f"only {waiting_writers(office)} wait"
                time.sleep(0.02)
        return [one.result(60) for one in running]


def by(office: Office, user: str, usecase: Callable[..., Any], *arguments: Any) -> Any:
    """One use case in its own transaction, without the client and the audit around it."""

    def call() -> Any:
        with office.store.write() as tx:
            principal = load_directory(tx).principal(UserId(user))
            return usecase(tx, principal, *arguments).data

    return call


def codes(outcomes: Sequence[Any]) -> Counter[str]:
    return Counter(
        str(one.code) if isinstance(one, DomainError) else type(one).__name__ for one in outcomes
    )


def count(location: Location, table: str) -> int:
    with connected(location) as conn:
        [[rows]] = conn.execute(f"SELECT count(*) FROM {table}").fetchall()
        return int(rows)


# --- On both databases ---


@pytest.mark.parametrize("users", [("fiona", "frank"), ("fiona", "fiona")])
def test_only_one_of_two_approvals_of_a_task_counts(office: Office, users: tuple[str, str]) -> None:
    office.buy()
    office.approve("maya")
    task = office.task("fiona")

    outcomes = at_once(office, [by(office, user, approve_request, task) for user in users])

    assert codes(outcomes) == {"ApprovalView": 1, "INVALID_STATE": 1}
    [winner] = [
        user for user, one in zip(users, outcomes, strict=True) if not isinstance(one, DomainError)
    ]
    done = office.show("dana")
    assert done["status"] == "completed"
    assert [step["acted_by"] for step in done["tasks"]] == ["maya", winner]


def test_two_clients_that_approve_one_task_get_one_ok_and_one_invalid_state(office: Office) -> None:
    office.buy()
    office.approve("maya")
    task = office.task("fiona")
    ready = threading.Barrier(2)

    def approve(user: str) -> Any:
        ready.wait(10)
        return office.call(user, "approve_request", task_id=task)

    with ThreadPoolExecutor(2) as pool:
        envelopes = list(pool.map(approve, ("fiona", "frank")))
    assert sorted((one["error"] or {}).get("code", "ok") for one in envelopes) == [
        "INVALID_STATE",
        "ok",
    ]


def test_both_of_two_approvals_that_a_step_waits_for_count(countersigned: Office) -> None:
    """Neither may overwrite the state that the other has just stored."""
    calls = [
        by(countersigned, user, approve_request, countersigned.task(user))
        for user in ("fiona", "frank")
    ]
    assert codes(at_once(countersigned, calls)) == {"ApprovalView": 2}
    assert countersigned.show("dana")["status"] == "completed"


def test_a_hundred_starts_with_one_key_make_one_request(office: Office) -> None:
    start = by(office, "dana", start_process_instance, PURCHASE, FORM, "one-key")
    outcomes = at_once(office, [start] * 100)
    assert codes(outcomes) == {"StartedView": 100}
    assert Counter(one.is_replay for one in outcomes) == {True: 99, False: 1}
    assert {one.instance_id for one in outcomes} == {"REQ-0001"}
    assert (count(office.path, "instances"), count(office.path, "idempotency_keys")) == (1, 1)


def test_starts_at_the_same_moment_get_different_ids(office: Office) -> None:
    starts = [
        by(office, user, start_process_instance, PURCHASE, FORM)
        for user in ("dana", "evan")
        for _ in range(20)
    ]
    outcomes = at_once(office, starts)
    assert codes(outcomes) == {"StartedView": 40}
    assert len({one.instance_id for one in outcomes}) == 40 == count(office.path, "instances")
    assert office.buy() == "REQ-0041"


def test_a_process_is_created_once(empty_office: Office) -> None:
    create = by(empty_office, "alice", create_process, purchase())
    outcomes = at_once(empty_office, [create] * 5)
    refused = [one for one in outcomes if isinstance(one, DomainError)]
    assert len(refused) == 4 and len({str(one) for one in refused}) == 1, codes(outcomes)
    assert count(empty_office.path, "process_versions") == 1


def test_a_draft_is_published_once(empty_office: Office) -> None:
    empty_office.ok("alice", "create_process", definition=purchase())
    publish = by(empty_office, "alice", publish_process, PURCHASE)
    outcomes = at_once(empty_office, [publish] * 5)
    assert len([one for one in outcomes if isinstance(one, DomainError)]) == 4, codes(outcomes)
    assert not any(isinstance(one, StoreBusy) for one in outcomes)
    assert empty_office.ok("alice", "get_process", process_key=PURCHASE)["current"]


def to_deliver(office: Office, count: int) -> datetime:
    """That many rows in the outbox, and a time at which all of them are due."""
    told = Notified("notify_office", frozenset({UserId("olivia")}))
    request = InstanceId(office.buy())
    with office.store.write() as tx:
        for _ in range(count):
            insert_delivery(tx, request, told)
    return datetime.now(UTC) + timedelta(seconds=1)


def claim(office: Office, now: datetime) -> Callable[[], str | None]:
    def call() -> str | None:
        with office.store.write() as tx:
            delivery = claim_delivery(tx, now, now + timedelta(minutes=1))
        return delivery and delivery.id

    return call


def test_workers_that_claim_at_the_same_moment_get_different_rows(office: Office) -> None:
    now = to_deliver(office, THREADS)
    claimed = at_once(office, [claim(office, now)] * THREADS)
    assert None not in claimed and len(set(claimed)) == THREADS, Counter(claimed)
    assert claim(office, now)() is None


# --- Only on PostgreSQL ---

only_postgres = pytest.mark.postgres(reason="SQLite has one lock for the whole file")


@contextmanager
def request_locked(office: Office, instance_id: str = "REQ-0001") -> Iterator[None]:
    with office.store.write() as tx:
        lock_instance(tx, InstanceId(instance_id))
        yield


@only_postgres
def test_a_change_waits_only_for_changes_of_the_same_request(office: Office) -> None:
    office.buy()
    office.buy()
    first, second = office.task("maya"), office.task("maya", "REQ-0002")
    impatient = Office(office.path)
    impatient.store = Store(office.path, busy_timeout=0.1)
    with request_locked(office):
        before = impatient.dump()
        busy = impatient.call("maya", "approve_request", task_id=first)
        assert busy["error"]["code"] == "BUSY"
        assert impatient.dump() == before
        assert impatient.show("dana")["status"] == "running", "a reader waits for nobody"
        impatient.ok("maya", "approve_request", task_id=second)
        assert impatient.buy() == "REQ-0003"
        impatient.ok("alice", "create_draft_from_published", process_key=PURCHASE)
        impatient.ok("alice", "publish_process", process_key=PURCHASE)
    office.ok("maya", "approve_request", task_id=first)


@only_postgres
def test_whoever_is_too_late_does_not_wait_for_the_others_in_the_line(office: Office) -> None:
    """The one who wins is followed by someone who keeps the lock. Everybody else came later."""
    office.buy()
    office.approve("maya")
    task = office.task("fiona")
    patient = Office(office.path)
    patient.store = Store(office.path, busy_timeout=60)
    office.store = Store(office.path, busy_timeout=3)
    all_told = threading.Event()

    def keep() -> None:
        with patient.store.write() as tx:
            lock_instance(tx, InstanceId("REQ-0001"))
            all_told.wait(30)

    def late(call: Callable[[], Any]) -> Any:
        try:
            return call()
        except (DomainError, StoreBusy) as error:
            return error

    def wait_for(waiting: int) -> None:
        deadline = time.monotonic() + 10
        while waiting_writers(office) < waiting:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    calls = [
        by(office, "frank", approve_request, task),
        by(office, "frank", reject_request, task, "Too expensive"),
        by(office, "fiona", transfer_task, task, "marcus"),
        by(office, "maya", approve_request, task),
        by(office, "evan", approve_request, task),
    ]
    with ThreadPoolExecutor(len(calls) + 1) as pool:
        with patient.store.write() as tx:
            winner = load_directory(tx).principal(UserId("fiona"))
            approve_request(tx, winner, task)
            keeper = pool.submit(keep)
            wait_for(1)
            told = [pool.submit(late, call) for call in calls]
            wait_for(1 + len(calls))
        try:
            answers = [one.result(20) for one in told]
        finally:
            all_told.set()
        keeper.result(10)

    assert [getattr(one, "code", repr(one)) for one in answers] == [
        "INVALID_STATE", "INVALID_STATE", "INVALID_STATE", "NOT_ASSIGNEE", "NOT_FOUND",
    ]  # fmt: skip
    at_leisure = [late(call) for call in calls]
    assert [(str(one), one.details) for one in answers] == [
        (str(one), one.details) for one in at_leisure
    ]
    assert answers[0].details["instance_status"] == "completed"


@only_postgres
def test_nobody_waits_to_see_what_an_approval_would_do(office: Office) -> None:
    office.buy()
    task = office.task("maya")
    impatient = Office(office.path)
    impatient.store = Store(office.path, busy_timeout=0.1)
    with request_locked(office):
        asked = impatient.call("maya", "approve_request", tokens=True, task_id=task)
    assert asked["error"]["code"] == "CONFIRMATION_REQUIRED"


@only_postgres
def test_a_worker_does_not_wait_for_another_one_that_is_claiming(office: Office) -> None:
    now = to_deliver(office, 2)
    office.store = Store(office.path, busy_timeout=0.1)
    with office.store.write() as tx:
        first = claim_delivery(tx, now, now + timedelta(minutes=1))
        second = claim(office, now)()
        assert first and second and first.id != second
        assert claim(office, now)() is None


@only_postgres
def test_a_deadlock_ends_as_busy_for_one_and_well_for_the_other(office: Office) -> None:
    """No tool takes locks in two orders. This is for the one that someone adds later."""
    office.buy()
    office.buy()
    both_have_one = threading.Barrier(2)

    def lock(first: str, second: str) -> str:
        try:
            with office.store.write() as tx:
                lock_instance(tx, InstanceId(first))
                both_have_one.wait(10)
                lock_instance(tx, InstanceId(second))
                return "ok"
        except StoreBusy:
            return "busy"

    with ThreadPoolExecutor(2) as pool:
        outcomes = pool.map(lock, ("REQ-0001", "REQ-0002"), ("REQ-0002", "REQ-0001"))
        assert sorted(outcomes) == ["busy", "ok"]


@only_postgres
def test_a_refresh_token_is_used_once_even_without_the_lock_for_sign_ins(store: Store) -> None:
    with store.write() as tx:
        insert_client(tx, ClientRecord("client", None, ["http://127.0.0.1/"], NOON))
        insert_sign_in(tx, SignInRecord("one", UserId("dana"), "client", "here", NOON))
        insert_tokens(tx, [SignInToken("hash", "one", "refresh", NOON + timedelta(days=1))], NOON)
    ready = threading.Barrier(8)

    def renew(_: int) -> bool:
        with store.write() as tx:
            tx.execute(select(instances)).all()  # so that every transaction has begun
            ready.wait(10)
            return mark_token_used(tx, "hash", NOON)

    with ThreadPoolExecutor(8) as pool:
        assert sorted(pool.map(renew, range(8))) == [False] * 7 + [True]


@only_postgres
def test_a_reset_waits_for_those_who_read(store: Store, path: Location) -> None:
    fresh = dump(path)
    office = Office(path)
    office.publish(purchase())
    office.buy()
    with store.read() as tx:
        rows = len(list_audit(tx))
        with pytest.raises(StoreBusy):
            Store(path, busy_timeout=0.05).reset()
        assert len(list_audit(tx)) == rows == 3
    store.reset()
    assert dump(path) == fresh
    office.publish(purchase())
    assert office.buy() == "REQ-0001"


@only_postgres
def test_a_reset_and_those_who_read_do_not_stop_each_other(store: Store, path: Location) -> None:
    """DROP TABLE takes one lock after another, which was a deadlock with a reading page."""
    patient = Store(path, busy_timeout=60)
    stop = threading.Event()

    def read() -> int:
        rounds = 0
        while not stop.is_set():
            with store.read() as tx:
                load_directory(tx)
                list_audit(tx)
                tx.execute(select(instances)).all()
            rounds += 1
            time.sleep(0.01)  # a reset only gets in when nobody reads
        return rounds

    with ThreadPoolExecutor(3) as pool:
        readers = [pool.submit(read) for _ in range(3)]
        try:
            for _ in range(5):
                patient.reset()
        finally:
            stop.set()
        assert all(reader.result(10) for reader in readers)
