import multiprocessing
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from multiprocessing.synchronize import Barrier
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError, StatementError

from flowforge.core.directory import Role, UserId
from flowforge.store import (
    AuditEntry,
    Store,
    insert_audit,
    list_audit,
    load_directory,
)

ALICE, DANA, MAYA, FIONA, FRANK, IVAN, INES = map(
    UserId, ["alice", "dana", "maya", "fiona", "frank", "ivan", "ines"]
)
NOW = datetime(2026, 12, 21, 10, 15, 0, 123456, tzinfo=UTC)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "flowforge.db"


@pytest.fixture
def store(path: Path) -> Store:
    store = Store(path)
    store.initialize()
    return store


def audit(tool: str, actor: UserId = DANA) -> AuditEntry:
    return AuditEntry(NOW, actor, tool, None, None, "ok")


def audited_tools(store: Store) -> list[str]:
    with store.read() as tx:
        return [entry.tool for entry in list_audit(tx)]


def dump(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return list(conn.iterdump())


# --- Creating the database ---


def test_initialize_seeds_the_company_and_creates_the_parent_directory(tmp_path: Path) -> None:
    store = Store(tmp_path / "missing" / "nested" / "flowforge.db")
    store.initialize()

    with store.read() as tx:
        directory = load_directory(tx)

    assert len(directory.users) == 10
    assert {d.id: d.manager_id for d in directory.departments.values()} == {
        "operations": "marcus",
        "engineering": "maya",
        "finance": "fiona",
        "it": "ivan",
    }
    assert directory.manager_of(DANA) == MAYA
    assert directory.with_role(Role.FINANCE) == {FIONA, FRANK}
    assert directory.with_role(Role.IT) == {IVAN, INES}
    assert directory.with_role(Role.ADMIN) == {ALICE}


def test_initialize_again_keeps_existing_rows_and_restores_missing_ones(
    store: Store, path: Path
) -> None:
    with store.write() as tx:
        insert_audit(tx, audit("kept"))
    before = dump(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM users WHERE id = 'olivia'")
        conn.execute("UPDATE users SET name = 'Renamed' WHERE id = 'dana'")

    store.initialize()

    with store.read() as tx:
        directory = load_directory(tx)
    assert UserId("olivia") in directory.users
    assert directory.users[DANA].name == "Renamed"
    assert len(dump(path)) == len(before)
    assert audited_tools(store) == ["kept"]


INITIALIZE_ROUNDS = 10


def initialize_repeatedly(directory: Path, barrier: Barrier) -> None:
    for number in range(INITIALIZE_ROUNDS):
        store = Store(directory / f"race-{number}" / "flowforge.db")
        barrier.wait(timeout=30)
        store.initialize()


def test_five_processes_initialize_one_missing_file_at_once(tmp_path: Path, path: Path) -> None:
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(5)
    workers = [
        context.Process(target=initialize_repeatedly, args=(tmp_path, barrier)) for _ in range(5)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=60)
    assert [worker.exitcode for worker in workers] == [0] * 5

    Store(path).initialize()
    once = dump(path)
    for number in range(INITIALIZE_ROUNDS):
        assert dump(tmp_path / f"race-{number}" / "flowforge.db") == once


# --- Transactions ---


@pytest.mark.parametrize("kind", ["write", "preview"])
def test_write_and_preview_hold_the_write_lock_before_any_statement(
    store: Store, path: Path, kind: str
) -> None:
    with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as other:
        with getattr(store, kind)():
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
        other.execute("BEGIN IMMEDIATE")


def test_a_second_writer_waits_for_the_first_and_sees_its_commit(store: Store, path: Path) -> None:
    trying, entered = threading.Event(), threading.Event()
    seen: list[str] = []

    def second() -> None:
        other = Store(path)
        trying.set()
        with other.write() as tx:
            entered.set()
            seen.extend(entry.tool for entry in list_audit(tx))
            insert_audit(tx, audit("second"))

    thread = threading.Thread(target=second)
    with store.write() as tx:
        thread.start()
        assert trying.wait(5)
        insert_audit(tx, audit("first"))
        assert not entered.wait(0.3)
    thread.join(10)

    assert seen == ["first"]
    assert audited_tools(store) == ["first", "second"]


def test_a_failed_write_leaves_nothing_behind(store: Store) -> None:
    with pytest.raises(RuntimeError, match="boom"), store.write() as tx:
        insert_audit(tx, audit("lost"))
        raise RuntimeError("boom")
    assert audited_tools(store) == []

    with store.write() as tx:
        insert_audit(tx, audit("next"))
    assert audited_tools(store) == ["next"]


def test_preview_shows_its_changes_inside_and_leaves_nothing_behind(store: Store) -> None:
    with store.preview() as tx:
        insert_audit(tx, audit("previewed"))
        assert [entry.tool for entry in list_audit(tx)] == ["previewed"]
    assert audited_tools(store) == []

    with pytest.raises(RuntimeError), store.preview() as tx:
        insert_audit(tx, audit("previewed"))
        raise RuntimeError
    assert audited_tools(store) == []


def test_a_read_keeps_one_snapshot_and_does_not_block_a_writer(store: Store, path: Path) -> None:
    with store.read() as tx:
        assert list_audit(tx) == []
        with Store(path).write() as other:
            insert_audit(other, audit("later"))
        assert list_audit(tx) == []
    assert audited_tools(store) == ["later"]


def test_foreign_keys_are_enforced(store: Store) -> None:
    with pytest.raises(IntegrityError), store.write() as tx:
        insert_audit(tx, audit("ghost", UserId("nobody")))


# --- Audit ---


def test_audit_entries_come_back_whole_in_the_order_written(store: Store) -> None:
    entries = [
        AuditEntry(
            NOW, DANA, "start", "instance", "REQ-0001", "ok", None, {"amount": 8000.0, "n": [1]}
        ),
        AuditEntry(NOW - timedelta(hours=1), MAYA, "approve", "task", "T1", "denied", "NOT_FOUND"),
        AuditEntry(NOW, ALICE, "list", None, None, "failed", "INVALID_INPUT", {}),
    ]
    for entry in entries:
        with store.write() as tx:
            insert_audit(tx, entry)
    with store.read() as tx:
        assert list_audit(tx) == entries


def test_datetimes_are_utc_on_the_way_out_and_never_naive_on_the_way_in(store: Store) -> None:
    local = NOW.astimezone(timezone(timedelta(hours=8)))
    with store.write() as tx:
        insert_audit(tx, AuditEntry(local, DANA, "t", None, None, "ok"))
        [entry] = list_audit(tx)
    assert entry.at == NOW
    assert entry.at.utcoffset() == timedelta(0)

    with pytest.raises(StatementError, match="naive"), store.write() as tx:
        insert_audit(tx, AuditEntry(NOW.replace(tzinfo=None), DANA, "t", None, None, "ok"))
