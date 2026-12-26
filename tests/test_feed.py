"""Changes whose transactions end in another order than the one in which they got their ids."""

import random
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, suppress
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from anyio import to_thread
from databases import connected, execute
from office import Office
from test_query_plans import statements
from test_resources import ADMIN, clients
from test_stream import (
    SCRIPT,
    Site,
    follow_as_the_page,
    needs_node,
    next_frame,
    quick,
    site,
)
from test_subscriptions import following, next_uri

from flowforge.core.directory import UserId
from flowforge.resources import REQUEST
from flowforge.store import AuditEntry, Tx, audit_after, insert_audit, named_place, newest_place
from flowforge.store.backends import MOST_ROWS_SINCE
from flowforge.web.board import read_board, read_delta

__all__ = ["quick", "site"]  # fixtures

pytestmark = pytest.mark.postgres(reason="SQLite has one writer, so ids have the order of commits")

TOGETHER = 5


def remind(tx: Tx, office: Office, request: str) -> int:
    """The row of a call that has changed this request. Returns its id."""
    office.time += timedelta(minutes=1)
    entry = AuditEntry(office.time, UserId("dana"), "remind_approvers", "instance", request, "ok")
    return insert_audit(tx, entry)


class Late:
    """Changes to REQ-0001, REQ-0002 and so on, with ids in this order, that nobody can see yet."""

    def __init__(self, office: Office) -> None:
        self._open: list[AbstractContextManager[Tx]] = []
        self.ids: list[int] = []
        for number in range(1, TOGETHER + 1):
            transaction = office.store.write()
            self._open.append(transaction)
            self.ids.append(remind(transaction.__enter__(), office, f"REQ-{number:04d}"))

    def commit_last(self) -> tuple[int, str]:
        """The id of the change, and its request."""
        self._open.pop().__exit__(None, None, None)
        return self.ids[len(self._open)], f"REQ-{len(self._open) + 1:04d}"

    def give_up(self) -> None:
        """What is left when a test has failed."""
        while self._open:
            self.commit_last()


@pytest.fixture
def busy(office: Office) -> Office:
    for _ in range(TOGETHER):
        office.buy()
    return office


@pytest.fixture
def late(busy: Office) -> Iterator[Callable[[], Late]]:
    begun: list[Late] = []

    def begin() -> Late:
        begun.append(Late(busy))
        return begun[-1]

    yield begin
    for one in begun:
        one.give_up()


# --- In the reverse order of the ids ---


def test_the_page_is_told_of_each_change_once(
    quick: None, busy: Office, site: Site, late: Callable[[], Late]
) -> None:
    with site.open() as stream:
        next_frame(stream)
        changes = late()
        for _ in range(TOGETHER):
            id_, request = changes.commit_last()
            frame = next_frame(stream)
            assert (frame.event, frame.calls) == ("delta", [id_])
            assert [one["id"] for one in frame.data["requests"]] == [request]
        busy.pending("maya")
        assert next_frame(stream).calls == [changes.ids[-1] + 1], "and nothing again"


@pytest.mark.anyio
async def test_a_subscriber_is_told_of_each_change_once(
    quick: None, busy: Office, late: Callable[[], Late]
) -> None:
    uris = [REQUEST.format(instance_id=f"REQ-{n:04d}") for n in range(1, TOGETHER + 1)]
    async with clients(busy.store, "in process", "auto", (ADMIN,)) as one:
        async with following(one[ADMIN], *uris) as subscription:
            changes = await to_thread.run_sync(late)
            for uri in reversed(uris):
                await to_thread.run_sync(changes.commit_last)
                assert await next_uri(subscription) == uri
            with pytest.raises(TimeoutError), anyio.fail_after(0.2):
                await anext(subscription)


# --- Many at once, and lost connections ---


def test_many_writers_and_some_that_fail(quick: None, busy: Office, site: Site) -> None:
    committed: list[int] = []

    def write(number: int) -> None:
        chance = random.Random(number)
        for _ in range(10):
            with suppress(InterruptedError), busy.store.write() as tx:
                id_ = remind(tx, busy, f"REQ-{number % TOGETHER + 1:04d}")
                time.sleep(chance.random() / 50)
                if chance.random() < 0.2:
                    raise InterruptedError
                committed.append(id_)

    with site.open() as stream, ThreadPoolExecutor(16) as pool:
        next_frame(stream)
        for running in [pool.submit(write, number) for number in range(16)]:
            running.result(30)
        with busy.store.write() as tx:
            end = remind(tx, busy, "REQ-0001")
        told: list[int] = []
        while end not in told:
            frame = next_frame(stream)
            assert frame.event == "delta"
            told += frame.calls
    assert sorted(told) == sorted([*committed, end])


def test_a_page_that_comes_back_is_told_of_what_ended_meanwhile(
    quick: None, busy: Office, site: Site, late: Callable[[], Late]
) -> None:
    with site.open() as stream:
        next_frame(stream)
        changes = late()
        changes.commit_last()
        last = next_frame(stream)
    ids = [changes.commit_last()[0] for _ in range(2)]
    with site.open(last.id) as stream:
        frame = next_frame(stream)
        assert (frame.event, frame.calls) == ("delta", ids)


def test_what_is_committed_while_the_server_has_no_connection_is_told(
    quick: None, busy: Office, site: Site, late: Callable[[], Late]
) -> None:
    with site.open() as stream:
        next_frame(stream)
        changes = late()
        with connected(busy.path) as conn:
            lost = conn.execute(
                "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE state = 'idle'"
                " AND application_name = current_setting('application_name')"
            ).fetchone()
        assert lost[0] >= 1, "the one that looks and reads"
        told = [changes.commit_last()[0] for _ in range(TOGETHER)]
        seen: list[int] = []
        while len(seen) < TOGETHER:
            seen += next_frame(stream).calls
    assert sorted(seen) == sorted(told)


def test_transactions_that_tell_nothing_send_nothing(quick: None, busy: Office, site: Site) -> None:
    streams = []
    try:
        for _ in range(3):  # each reads another state, with the same calls in it
            execute(busy.path, "SELECT pg_current_xact_id()")
            streams.append(site.open())
            next_frame(streams[-1])
        site.store.settle()
        busy.pending("maya")
        assert [len(next_frame(stream).calls) for stream in streams] == [1, 1, 1]
    finally:
        for stream in streams:
            stream.close()


# --- A place that nobody was given ---

LONG = 60_000


@pytest.fixture
def long_log(busy: Office) -> Office:
    """Most of its rows are from one old transaction."""
    execute(
        busy.path,
        "INSERT INTO audit_log (at, actor_id, tool, outcome) SELECT now(), 'dana', "
        f"'remind_approvers', 'failed' FROM generate_series(1, {LONG})",
    )
    # A place goes back to the oldest transaction that is open anywhere on the server.
    deadline = time.monotonic() + 60
    with connected(busy.path) as conn:
        while not conn.execute(
            "SELECT max(transaction_id) < pg_snapshot_xmin(pg_current_snapshot()) FROM audit_log"
        ).fetchone()[0]:
            assert time.monotonic() < deadline
            time.sleep(0.05)
    for _ in range(3):
        busy.pending("maya")
    return busy


def rows_looked_at(office: Office, call: Callable[[], object]) -> int:
    """How many rows of the log PostgreSQL visits for the statements that the call runs."""
    with statements() as seen:
        call()
    looked_at = 0

    def visit(plan: dict[str, Any]) -> None:
        nonlocal looked_at
        if plan.get("Relation Name") == "audit_log":
            passed_over = plan.get("Rows Removed by Filter", 0)
            looked_at += (plan["Actual Rows"] + passed_over) * plan["Actual Loops"]
        for part in plan.get("Plans", ()):
            visit(part)

    with office.store.read() as tx:
        for sql, parameters in seen:
            if sql.startswith("SELECT"):
                explain = f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}"
                [[found]] = tx.connection().exec_driver_sql(explain, parameters)
                visit(found[0]["Plan"])
    return looked_at


def test_a_made_up_place_does_not_make_the_server_read_the_whole_log(
    long_log: Office, site: Site
) -> None:
    with long_log.store.read() as tx:
        place = newest_place(tx)
    assert place is not None
    next_one = place.state.split(":")[1]

    def ask(last_event_id: str) -> str:
        with site.open(last_event_id) as stream:
            return str(next_frame(stream).event)

    def ask_for_the_board() -> None:
        assert ask("") == "snapshot"

    usual = rows_looked_at(long_log, ask_for_the_board)
    assert usual < LONG
    for open_ones in ("", "4", "4,5"):
        name = f"{place.newest.id}-3:{next_one}:{open_ones}"

        def ask_from_there(name: str = name) -> None:
            assert ask(name) == "snapshot"

        assert rows_looked_at(long_log, ask_from_there) < usual + 2 * MOST_ROWS_SINCE


@pytest.mark.parametrize("is_analyzed", [False, True])
def test_reading_on_from_a_place_looks_only_at_the_rows_since(
    long_log: Office, is_analyzed: bool
) -> None:
    if is_analyzed:
        execute(long_log.path, "ANALYZE audit_log")
    with long_log.store.read() as tx:
        place = newest_place(tx)
    assert place is not None
    long_log.pending("maya")

    def read_on() -> None:
        with long_log.store.read() as tx:
            again = named_place(tx, place.name)
            assert again == place
            assert len(audit_after(tx, again, 201) or ()) == 1

    assert rows_looked_at(long_log, read_on) < 100


@pytest.mark.parametrize(
    "state", ["3:2:", "0:5:", "010:020:", "08:09:", " 3:5:", "3:5", "3:5:,", "3:5:4;", "9" * 30]
)
def test_what_is_no_state_of_the_log_gets_the_board(busy: Office, site: Site, state: str) -> None:
    with site.open(f"1-{state}") as stream:
        assert next_frame(stream).event == "snapshot"


# --- What the page and the table make of it ---


@needs_node
def test_the_page_puts_a_late_call_where_it_belongs(
    busy: Office, tmp_path: Path, late: Callable[[], Late]
) -> None:
    script = tmp_path / "board.mjs"
    script.write_text(SCRIPT.read_text("utf-8"), "utf-8")
    changes, frames = late(), []
    with busy.store.read() as tx:
        first, place = read_board(tx).model_dump(mode="json"), newest_place(tx)
    for _ in range(TOGETHER):
        changes.commit_last()
        with busy.store.read() as tx:
            assert place is not None
            delta, place = read_delta(tx, place), newest_place(tx)
            assert delta is not None
            now = read_board(tx).model_dump(mode="json")
        frames.append({"delta": delta.model_dump(mode="json"), "board": now})
    follow_as_the_page(script, first, frames)


def test_rows_from_another_server_are_not_new_forever(busy: Office) -> None:
    execute(busy.path, "UPDATE audit_log SET transaction_id = '9000000000000'")
    store = Office(busy.path).store
    with store.read() as tx:
        place = newest_place(tx)
        assert place is not None and audit_after(tx, place, 1) == []


def test_a_database_from_before_the_column_gets_it(busy: Office) -> None:
    execute(busy.path, "ALTER TABLE audit_log DROP COLUMN transaction_id")
    again = Office(busy.path)
    with again.store.read() as tx:
        place = newest_place(tx)
        assert place is not None and audit_after(tx, place, 1) == []
    again.buy()
    with again.store.read() as tx:
        assert [entry.tool for _, entry in audit_after(tx, place, 9) or ()] == [
            "start_process_instance"
        ]
