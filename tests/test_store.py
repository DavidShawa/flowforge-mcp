import json
import multiprocessing
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from multiprocessing.synchronize import Barrier
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import definitions
import pytest
from databases import Location, NewDatabase, connected, dump, dump_file, execute
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError, StatementError

from flowforge.core.definition import ProcessDefinition, Scalar, ValidatedDefinition
from flowforge.core.directory import Role, UserId
from flowforge.core.engine import apply, start
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.state import (
    Handover,
    InstanceId,
    InstanceState,
    Notified,
    Reject,
    Resubmit,
    Task,
    TaskId,
    Token,
    TokenId,
    Transfer,
)
from flowforge.examples import load_example
from flowforge.store import (
    AuditEntry,
    ConfirmationToken,
    LockedProcess,
    Store,
    StoreBusy,
    Tx,
    UsedKey,
    backends,
    find_confirmation,
    find_instances,
    find_key,
    insert_audit,
    insert_confirmation,
    insert_draft,
    insert_instance,
    insert_key,
    insert_notifications,
    insert_process,
    insert_reminder,
    instance_of_task,
    list_audit,
    load_directory,
    load_instance,
    load_process,
    load_reminders,
    lock_instance,
    lock_process,
    mark_confirmation_used,
    next_instance_id,
    publish_draft,
    replace_draft,
    save_instance,
    search_audit,
    tasks_awaiting,
    texts,
)
from flowforge.store.texts import SEPARATOR

ALICE, DANA, MAYA, FIONA, FRANK, IVAN, INES = map(
    UserId, ["alice", "dana", "maya", "fiona", "frank", "ivan", "ines"]
)
STORED_SCHEMA = Path(__file__).parent / "stored_schema.json"
NOW = datetime(2026, 12, 21, 10, 15, 0, 123456, tzinfo=UTC)


def audit(tool: str, actor: UserId = DANA) -> AuditEntry:
    return AuditEntry(NOW, actor, tool, None, None, "ok")


def purchase(threshold: Scalar = 5000, name: str = "Purchase Approval") -> ProcessDefinition:
    return ProcessDefinition.model_validate(definitions.purchase(threshold) | {"name": name})


def locked(tx: Tx, key: str = "purchase_approval") -> LockedProcess:
    process = lock_process(tx, key)
    assert process is not None
    return process


def save(tx: Tx, state: InstanceState) -> None:
    save_instance(tx, lock_instance(tx, state.id), state)


def publish(tx: Tx, definition: ProcessDefinition) -> int:
    insert_process(tx, definition)
    return publish_draft(tx, locked(tx, definition.key)).id


def pending(task_id: str, *candidates: UserId, token: str = "K1") -> Task:
    return Task(
        TaskId(task_id),
        TokenId(token),
        "manager_approval",
        1,
        frozenset(candidates),
        "pending",
    )


def running(instance_id: str, *tasks: Task, **changes: Any) -> InstanceState:
    """One token per task, resting where the task is."""
    state = InstanceState(
        id=InstanceId(instance_id),
        applicant=DANA,
        form={"item": "Oscilloscope", "amount": 8000},
        status="running",
        round=1,
        next_seq=3,
        tokens=tuple(Token(task.token_id, task.node_id, "to_manager") for task in tasks),
        tasks=tasks,
    )
    return replace(state, **changes)


def raises(code: ErrorCode) -> Any:
    return pytest.raises(DomainError, check=lambda error: error.code == code)


def audited_tools(store: Store) -> list[str]:
    with store.read() as tx:
        return [entry.tool for entry in list_audit(tx)]


def wait_until(holds: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not holds():
        assert time.monotonic() < deadline
        time.sleep(0.001)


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
    execute(
        path,
        "DELETE FROM users WHERE id = 'olivia'",
        "UPDATE users SET name = 'Renamed' WHERE id = 'dana'",
    )

    store.initialize()

    with store.read() as tx:
        directory = load_directory(tx)
    assert UserId("olivia") in directory.users
    assert directory.users[DANA].name == "Renamed"
    assert len(dump(path)) == len(before)
    assert audited_tools(store) == ["kept"]


def test_a_change_to_the_company_is_seen_at_once_and_a_reset_undoes_it(
    store: Store, path: Path
) -> None:
    def dana() -> tuple[str, set[Role]]:
        with store.read() as tx:
            user = load_directory(tx).users[DANA]
        return user.name, set(user.roles)

    before = dana()
    execute(path, "UPDATE users SET name = 'Renamed', roles = '[\"it\"]' WHERE id = 'dana'")
    assert dana() == ("Renamed", {Role.IT})
    store.reset()
    assert dana() == before == ("Dana Lee", {Role.EMPLOYEE})


INITIALIZE_ROUNDS = 10


def initialize_all(locations: list[Location], barrier: Barrier) -> None:
    try:
        for location in locations:
            store = Store(location)
            barrier.wait(timeout=30)
            store.initialize()
    except BaseException:
        barrier.abort()  # so the other workers fail now instead of waiting for this one
        raise


def initialize_from_five_processes(locations: list[Location]) -> None:
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(5)
    workers = [context.Process(target=initialize_all, args=(locations, barrier)) for _ in range(5)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=60)
    assert [worker.exitcode for worker in workers] == [0] * 5


def test_five_processes_initialize_one_missing_database_at_once(
    new_database: NewDatabase, tmp_path: Path, path: Location
) -> None:
    locations = [new_database(tmp_path / f"race-{n}") for n in range(INITIALIZE_ROUNDS)]
    initialize_from_five_processes(locations)
    Store(path).initialize()
    once = dump(path)
    for location in locations:
        assert dump(location) == once
        if isinstance(location, Path):
            assert dump_file(location) == dump_file(path)


@pytest.mark.sqlite(reason="it waits for readers on PostgreSQL, see test_concurrency.py")
def test_reset_restores_the_seed_while_another_connection_is_open(store: Store, path: Path) -> None:
    fresh = dump(path)
    inode = path.stat().st_ino
    with store.write() as tx:
        version_id = publish(tx, purchase())
        rejected = replace(pending("T1", MAYA), status="rejected", acted_by=MAYA)
        cancelled = replace(
            pending("T2", FRANK, token="K2"), status="cancelled", cancelled_by=TaskId("T1")
        )
        insert_instance(tx, version_id, running("REQ-0001", rejected, cancelled))
        insert_notifications(
            tx, InstanceId("REQ-0001"), [Notified("notify_office", frozenset({ALICE}))]
        )
        insert_confirmation(tx, ConfirmationToken("hash", DANA, "print", NOW))
        handed = replace(
            pending("T3", INES), handovers=(Handover(MAYA, FRANK), Handover(FRANK, INES))
        )
        insert_instance(tx, version_id, running("REQ-0002", handed))
        insert_reminder(tx, lock_instance(tx, "REQ-0002"), NOW, [handed])
        insert_key(tx, DANA, "k1", UsedKey("purchase_approval", {}, InstanceId("REQ-0002")))
        insert_audit(tx, audit("old"))

    other = Store(path)
    with other.read() as tx:
        assert len(list_audit(tx)) == 1
        store.reset()
        assert len(list_audit(tx)) == 1

    assert audited_tools(other) == []
    assert dump(path) == fresh
    assert path.stat().st_ino == inode
    with other.write() as tx:
        insert_audit(tx, audit("new"))
    assert audited_tools(store) == ["new"]


@pytest.mark.sqlite(reason="no older version wrote to PostgreSQL")
def test_a_file_from_before_transfers_reminders_and_keys_gets_their_tables(
    store: Store, path: Path
) -> None:
    complete = sorted(dump_file(path))
    with closing(sqlite3.connect(path)) as conn, conn:
        for table in ("reminder_recipients", "reminders", "task_handovers", "idempotency_keys"):
            conn.execute(f"DROP TABLE {table}")
    assert sorted(dump_file(path)) != complete
    store.initialize()
    assert sorted(dump_file(path)) == complete


def from_before_indexes_and_texts(directory: Path, source: Path) -> Path:
    """The same rows in a file with the schema from before the indexes and the texts for search."""
    directory.mkdir()
    old = directory / "flowforge.db"
    schema: dict[str, str] = json.loads(STORED_SCHEMA.read_text("utf-8"))
    tables = [name for name, sql in schema.items() if sql.startswith("CREATE TABLE")]
    tables.remove("instance_texts")
    with closing(sqlite3.connect(old)) as conn, conn:
        conn.execute("ATTACH ? AS source", (str(source),))
        for name in (*tables, "one_draft_per_process"):
            conn.execute(schema[name])
        for table in tables:
            conn.execute(f"INSERT INTO main.{table} SELECT * FROM source.{table}")
    return old


def fill(store: Store) -> None:
    with store.write() as tx:
        handed = replace(pending("REQ-0001-T1", FRANK), handovers=(Handover(MAYA, FRANK),))
        insert_instance(tx, publish(tx, purchase()), running("REQ-0001", handed))
        insert_reminder(tx, lock_instance(tx, "REQ-0001"), NOW, [handed])
        insert_audit(tx, AuditEntry(NOW, DANA, "start", "instance", "REQ-0001", "ok"))
        insert_audit(tx, AuditEntry(NOW, DANA, "approve", "task", "REQ-0001-T1", "denied"))


@pytest.mark.sqlite(reason="no older version wrote to PostgreSQL")
def test_a_file_from_before_the_indexes_and_texts_gets_them_and_keeps_its_rows(
    store: Store, path: Path, tmp_path: Path
) -> None:
    fill(store)
    complete = sorted(dump_file(path))
    old = from_before_indexes_and_texts(tmp_path / "old", path)
    missing = set(complete) - set(dump_file(old))
    assert {line.split("(")[0].strip() for line in missing if "INDEX" not in line} == {
        "CREATE TABLE instance_texts",
        'INSERT INTO "instance_texts" VALUES',
        "CREATE TRIGGER drop_outdated_text AFTER UPDATE OF form ON instances WHEN new.form IS NOT "
        "old.form BEGIN DELETE FROM instance_texts WHERE instance_id = new.id; END;",
    }
    assert any(line.startswith("CREATE INDEX") for line in missing)
    for _ in range(2):
        Store(old).initialize()
        assert sorted(dump_file(old)) == complete


@pytest.mark.sqlite(reason="no older version wrote to PostgreSQL")
def test_five_processes_add_the_indexes_and_texts_to_one_old_file_at_once(
    store: Store, path: Path, tmp_path: Path
) -> None:
    fill(store)
    old = [
        from_before_indexes_and_texts(tmp_path / f"race-{number}", path)
        for number in range(INITIALIZE_ROUNDS)
    ]
    initialize_from_five_processes(list(old))
    for upgraded in old:
        assert sorted(dump_file(upgraded)) == sorted(dump_file(path))


def test_a_request_that_older_code_wrote_after_the_upgrade_gets_its_text_at_the_next_start(
    store: Store, path: Path
) -> None:
    fill(store)
    complete = dump(path)
    execute(path, "DELETE FROM instance_texts")
    store.initialize()
    assert dump(path) == complete


@pytest.mark.sqlite(reason="no older version wrote to PostgreSQL")
def test_a_text_that_older_code_left_outdated_is_right_after_the_next_start(
    store: Store, path: Path
) -> None:
    def found(text: str) -> list[InstanceId]:
        everything: dict[str, Any] = {"status": None, "process_key": None, "involvement": None}
        with store.read() as tx:
            return find_instances(tx, ALICE, None, **everything, text=text, limit=10)[0]

    fill(store)
    # What the code from before the texts runs when dana resubmits: it does not know their table.
    execute(path, """UPDATE instances SET form = '{"item": "Zirkel"}' WHERE id = 'REQ-0001'""")
    store.initialize()
    assert found("zirkel") == ["REQ-0001"]
    assert found("oscilloscope") == []


def test_reset_works_on_a_missing_file(path: Path) -> None:
    store = Store(path)
    store.reset()
    with store.read() as tx:
        assert len(load_directory(tx).users) == 10


# --- Transactions ---


@pytest.mark.sqlite(reason="PostgreSQL has many writers. test_concurrency.py has its locks")
@pytest.mark.parametrize("kind", ["write", "preview"])
def test_write_and_preview_hold_the_write_lock_before_any_statement(
    store: Store, path: Path, kind: str
) -> None:
    with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as other:
        with getattr(store, kind)():
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
        other.execute("BEGIN IMMEDIATE")


@pytest.mark.sqlite(reason="PostgreSQL has many writers. test_concurrency.py has its locks")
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


@pytest.mark.sqlite(reason="PostgreSQL has many writers. test_concurrency.py has its locks")
def test_a_lock_that_is_not_free_in_time_is_reported_as_busy(store: Store, path: Path) -> None:
    impatient = Store(path, busy_timeout=0.05)
    with store.write():
        with impatient.read() as tx:  # readers do not wait for a writer
            assert list_audit(tx) == []
        for attempt in (impatient.write, impatient.preview):
            with pytest.raises(StoreBusy), attempt():
                raise AssertionError("the lock is taken")
        for begin in (impatient.initialize, impatient.reset):
            with pytest.raises(StoreBusy):
                begin()
    with impatient.write() as tx:
        insert_audit(tx, audit("next"))
    assert audited_tools(store) == ["next"]


@pytest.mark.sqlite(reason="there is no file")
def test_a_new_file_that_stays_locked_is_reported_as_busy(path: Path) -> None:
    with closing(sqlite3.connect(path, isolation_level=None)) as other:
        other.execute("BEGIN EXCLUSIVE")
        with pytest.raises(StoreBusy):
            Store(path, busy_timeout=0.05).initialize()


@pytest.mark.sqlite(reason="PostgreSQL queues its writers itself")
def test_writers_of_one_store_get_their_turn_in_the_order_in_which_they_came(store: Store) -> None:
    def write(name: str) -> None:
        with store.write() as tx:
            insert_audit(tx, audit(name))

    names = [f"writer {number}" for number in range(8)]
    threads = [threading.Thread(target=write, args=(name,)) for name in names]
    with store.preview():
        for place, thread in enumerate(threads, 1):
            thread.start()
            wait_until(lambda place=place: len(store._backend._turns._waiting) == place)  # type: ignore[misc]
    for thread in threads:
        thread.join(10)
    assert audited_tools(store) == names


@pytest.mark.sqlite(reason="PostgreSQL queues its writers itself")
def test_a_writer_that_gives_up_does_not_keep_the_others_waiting(path: Path) -> None:
    store = Store(path, busy_timeout=0.05)
    store.initialize()
    with store.write() as tx:
        insert_audit(tx, audit("first"))
        with ThreadPoolExecutor() as pool:
            for attempt in [pool.submit(store.write().__enter__) for _ in range(3)]:
                with pytest.raises(StoreBusy):
                    attempt.result(10)
    with store.write() as tx:
        insert_audit(tx, audit("next"))
    assert audited_tools(store) == ["first", "next"]


def write_soon(store: Store, name: str) -> None:
    """In another thread, because a turn that nobody gives back would block this one."""

    def write() -> None:
        with store.write() as tx:
            insert_audit(tx, audit(name))

    with ThreadPoolExecutor(1) as pool:
        pool.submit(write).result(10)


@pytest.fixture
def ctrl_c() -> Iterator[None]:
    """SIGINT raises KeyboardInterrupt, also in a job that a shell started in the background."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)


@pytest.mark.sqlite(reason="PostgreSQL queues its writers itself")
@pytest.mark.usefixtures("ctrl_c")
def test_a_writer_that_is_interrupted_while_it_waits_leaves_the_queue(store: Store) -> None:
    writing, done = threading.Event(), threading.Event()

    def first() -> None:
        with store.write() as tx:
            insert_audit(tx, audit("first"))
            writing.set()
            wait_until(lambda: len(store._backend._turns._waiting) == 1)
            signal.pthread_kill(threading.main_thread().ident or 0, signal.SIGINT)
            done.wait(10)

    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(first)
        assert writing.wait(5)
        with pytest.raises(KeyboardInterrupt), store.write():
            raise AssertionError("the turn is taken")
        done.set()
        running.result(10)
    write_soon(store, "next")
    assert audited_tools(store) == ["first", "next"]


@pytest.mark.sqlite(reason="PostgreSQL queues its writers itself")
def test_a_writer_that_is_interrupted_just_as_it_is_called_passes_its_turn_on(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Interrupted(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert super().wait(timeout)
            raise KeyboardInterrupt

    with ThreadPoolExecutor(2) as pool:
        with store.write() as tx:
            insert_audit(tx, audit("first"))
            with monkeypatch.context() as patched:
                patched.setattr(backends, "threading", SimpleNamespace(Event=Interrupted))
                interrupted = pool.submit(store.write().__enter__)
                wait_until(lambda: len(store._backend._turns._waiting) == 1)
            following = pool.submit(write_soon, store, "next")
            wait_until(lambda: len(store._backend._turns._waiting) == 2)
        with pytest.raises(KeyboardInterrupt):
            interrupted.result(10)
        following.result(10)
    assert audited_tools(store) == ["first", "next"]


@pytest.mark.sqlite(reason="PostgreSQL queues its writers itself")
def test_a_timeout_that_no_thread_can_wait_for_does_not_block_the_queue(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.write(), monkeypatch.context() as patched, ThreadPoolExecutor(1) as pool:
        patched.setattr(store._backend, "_busy_timeout", threading.TIMEOUT_MAX * 2)
        with pytest.raises(OverflowError):
            pool.submit(store.write().__enter__).result(10)
    write_soon(store, "next")
    assert audited_tools(store) == ["next"]


def test_more_callers_than_any_pool_has_connections_can_read_at_once(store: Store) -> None:
    callers = 20  # the default is 15
    everyone = threading.Barrier(callers)

    def read() -> int:
        with store.read() as tx:
            found = len(load_directory(tx).users)
            everyone.wait(10)  # so that all of them hold a connection now
            return found

    with ThreadPoolExecutor(callers) as pool:
        found = [pool.submit(read) for _ in range(callers)]
        assert [one.result(20) for one in found] == [10] * callers


def test_another_database_error_is_not_busy(store: Store) -> None:
    with pytest.raises(DBAPIError, match="missing"), store.write() as tx:
        tx.execute(text("SELECT * FROM missing"))


@pytest.mark.sqlite(reason="the driver of PostgreSQL gives every error a code")
def test_an_error_without_a_code_is_not_busy(store: Store) -> None:
    with pytest.raises(OperationalError, match="decode"), store.read() as tx:
        tx.execute(text("SELECT CAST(x'ff' AS TEXT)")).all()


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


def test_a_violation_found_at_commit_rolls_back_and_releases_the_lock(store: Store) -> None:
    orphan = replace(pending("T1", MAYA), status="cancelled", cancelled_by=TaskId("missing"))
    with pytest.raises(IntegrityError), store.write() as tx:
        insert_audit(tx, audit("lost"))
        insert_instance(tx, publish(tx, purchase()), running("REQ-0001", orphan))
    assert audited_tools(store) == []
    with store.write() as tx:
        insert_audit(tx, audit("next"))
    assert audited_tools(store) == ["next"]


# --- Process versions ---


def test_a_new_process_is_a_draft_until_published(store: Store) -> None:
    with store.write() as tx:
        draft = insert_process(tx, purchase())
        assert (draft.version_no, draft.status, draft.definition) == (1, "draft", purchase())
        record = load_process(tx, "purchase_approval")
        assert (record.name, record.current, record.draft) == ("Purchase Approval", None, draft)

        published = publish_draft(tx, locked(tx))
        assert published == replace(draft, status="published")
    with store.read() as tx:
        record = load_process(tx, "purchase_approval")
        assert (record.current, record.draft) == (published, None)


def test_the_next_draft_leaves_the_current_version_alone_until_published(store: Store) -> None:
    with store.write() as tx:
        insert_process(tx, purchase())
        first = publish_draft(tx, locked(tx))
        second = insert_draft(tx, locked(tx), purchase(7000, "Renamed"))
        record = load_process(tx, "purchase_approval")
        assert second.version_no == 2
        assert (record.name, record.current, record.draft) == ("Purchase Approval", first, second)

        replaced = replace_draft(tx, locked(tx), purchase(10000, "Renamed twice"))
        assert replaced == replace(second, definition=purchase(10000, "Renamed twice"))
        assert load_process(tx, "purchase_approval").current == first

        published = publish_draft(tx, locked(tx))
        record = load_process(tx, "purchase_approval")
        assert (record.name, record.current, record.draft) == ("Renamed twice", published, None)
        assert insert_draft(tx, locked(tx), purchase()).version_no == 3


def test_definitions_keep_int_float_and_bool_apart(store: Store) -> None:
    for number, threshold in enumerate([5000, 5000.0, True]):
        definition = purchase(threshold).model_copy(update={"key": f"process_{number}"})
        with store.write() as tx:
            insert_process(tx, definition)
            draft = load_process(tx, definition.key).draft
        assert draft is not None
        assert draft.definition.model_dump_json() == definition.model_dump_json()


def test_draft_and_publish_rules(store: Store) -> None:
    with store.write() as tx:
        with raises(ErrorCode.NOT_FOUND):
            load_process(tx, "purchase_approval")
        assert lock_process(tx, "purchase_approval") is None

        insert_process(tx, purchase())
        with raises(ErrorCode.INVALID_STATE):
            insert_process(tx, purchase())
        with raises(ErrorCode.INVALID_STATE):
            insert_draft(tx, locked(tx), purchase())

        publish_draft(tx, locked(tx))
        with raises(ErrorCode.INVALID_STATE):
            insert_process(tx, purchase())
        with raises(ErrorCode.INVALID_STATE):
            replace_draft(tx, locked(tx), purchase(1))
        with raises(ErrorCode.INVALID_STATE):
            publish_draft(tx, locked(tx))


def test_a_published_version_is_not_written_whatever_the_caller_has_read(store: Store) -> None:
    with store.write() as tx:
        insert_process(tx, purchase())
        read_before = locked(tx)
        published = publish_draft(tx, read_before)
        assert read_before.draft is not None
        with raises(ErrorCode.INVALID_STATE):
            replace_draft(tx, read_before, purchase(1))
        with raises(ErrorCode.INVALID_STATE):
            publish_draft(tx, read_before)
        assert load_process(tx, "purchase_approval").current == published


def test_the_state_of_one_request_is_not_saved_under_the_lock_of_another(store: Store) -> None:
    with store.write() as tx:
        version_id = publish(tx, purchase())
        for number in (1, 2):
            insert_instance(tx, version_id, running(f"REQ-000{number}"))
        with pytest.raises(ValueError, match="REQ-0001 is locked"):
            save_instance(tx, lock_instance(tx, "REQ-0001"), running("REQ-0002"))


def test_the_database_itself_refuses_a_second_draft_or_a_repeated_version(
    store: Store, path: Path
) -> None:
    with store.write() as tx:
        publish(tx, purchase())
        insert_draft(tx, locked(tx), purchase())
    row = "INSERT INTO process_versions (process_key, version_no, status, definition) VALUES "
    for refused in ("3, 'draft'", "1, 'published'"):
        with pytest.raises(Exception, match="(?i)unique"):
            execute(path, f"{row} ('purchase_approval', {refused}, '{{}}')")
    execute(path, f"{row} ('purchase_approval', 3, 'published', '{{}}')")


# --- Instances ---


def test_an_instance_survives_a_round_trip_and_every_later_save(store: Store) -> None:
    form = {"int": 8000, "float": 8000.0, "true": True, "one": 1, "text": "1", "café": "naïve ✓"}
    # More than ten tokens and tasks, in an order that sorting by id would not give back.
    many = [pending(f"T{n}", MAYA, FIONA, token=f"K{n}") for n in (12, 3, 10, 1, 2, 11, 4, 9, 5)]
    first = running("REQ-0001", *many, form=form, next_seq=13)
    approved = replace(many[0], status="approved", acted_by=MAYA, comment="Fine")
    rejected = replace(many[1], status="rejected", acted_by=FIONA, candidates=frozenset({FIONA}))
    cancelled = replace(many[2], status="cancelled", cancelled_by=rejected.id)
    retried = replace(pending("T13", FRANK, token="K3"), round=2)
    later = replace(
        first,
        applicant=UserId("evan"),
        form={"int": 1.0},
        status="returned",
        round=2,
        next_seq=20,
        tokens=(Token(TokenId("K19"), "merge", None), *reversed(first.tokens[1:3])),
        tasks=(approved, rejected, cancelled, *many[3:], retried),
    )
    completed = replace(later, status="completed", tokens=())

    with store.write() as tx:
        version_id = publish(tx, purchase())
        insert_instance(tx, version_id, first)
    for state in (first, later, completed):
        with store.write() as tx:
            save(tx, state)
        with store.read() as tx:
            record = load_instance(tx, state.id)
        assert record.state == state
        types = {name: type(value) for name, value in record.state.form.items()}
        assert types == {name: type(value) for name, value in state.form.items()}
        assert record.version.id == version_id
        assert record.defn.definition == purchase()


def test_two_instances_stay_on_the_version_they_started_with(store: Store) -> None:
    with store.write() as tx:
        old = publish(tx, purchase(5000))
        insert_instance(tx, old, running("REQ-0001", pending("T1", MAYA)))
    with store.write() as tx:
        insert_draft(tx, locked(tx), purchase(10000))
        new = publish_draft(tx, locked(tx)).id
        # Token ids are unique per instance only, so both instances use K1.
        insert_instance(tx, new, running("REQ-0002", pending("T2", MAYA)))
    with store.write() as tx:
        save(tx, running("REQ-0001", pending("T1", MAYA), tokens=()))
    with store.read() as tx:
        first = load_instance(tx, InstanceId("REQ-0001"))
        second = load_instance(tx, InstanceId("REQ-0002"))
    assert (first.version.version_no, first.defn.definition) == (1, purchase(5000))
    assert (second.version.version_no, second.defn.definition) == (2, purchase(10000))
    assert first.state.tokens == ()
    assert second.state == running("REQ-0002", pending("T2", MAYA))


def test_an_instance_needs_a_published_version(store: Store) -> None:
    with store.write() as tx:
        draft = insert_process(tx, purchase())
        with raises(ErrorCode.INVALID_STATE):
            insert_instance(tx, draft.id, running("REQ-0001"))
        with raises(ErrorCode.NOT_FOUND):
            insert_instance(tx, draft.id + 1, running("REQ-0001"))


def test_unknown_instances_and_tasks_are_not_found(store: Store) -> None:
    with store.write() as tx:
        with raises(ErrorCode.NOT_FOUND):
            load_instance(tx, InstanceId("REQ-0001"))
        with raises(ErrorCode.NOT_FOUND):
            save(tx, running("REQ-0001"))
        with raises(ErrorCode.NOT_FOUND):
            instance_of_task(tx, TaskId("T1"))


def test_comments_come_back_as_they_were_written(store: Store) -> None:
    comment = '"quoted" \\ nul\x00 line\n \u6905 \U0001f4ba \u2028'
    task = replace(pending("T1", FRANK), handovers=(Handover(MAYA, FRANK, comment),))
    state = running("REQ-0001", replace(task, status="approved", acted_by=FRANK, comment=comment))
    with store.write() as tx:
        insert_instance(tx, publish(tx, purchase()), state)
        assert load_instance(tx, state.id).state == state


@pytest.mark.sqlite(reason="RAISE in a trigger")
def test_a_save_writes_only_the_task_that_changed(store: Store, path: Path) -> None:
    first, second = pending("T1", MAYA, FIONA), pending("T2", FRANK, token="K2")
    state = running("REQ-0001", first, second)
    with store.write() as tx:
        insert_instance(tx, publish(tx, purchase()), state)
    execute(
        path,
        *(
            f"CREATE TRIGGER {table}_{verb} BEFORE {verb} ON {table} WHEN {row}.{column} = 'T2' "
            "BEGIN SELECT RAISE(ABORT, 'T2 was written'); END"
            for table, column in (("tasks", "id"), ("task_candidates", "task_id"))
            for verb, row in (("INSERT", "new"), ("UPDATE", "new"), ("DELETE", "old"))
        ),
    )
    approved = replace(first, status="approved", acted_by=MAYA, candidates=frozenset({MAYA}))
    with store.write() as tx:
        save(tx, replace(state, tasks=(approved, second)))
        assert load_instance(tx, state.id).state.tasks == (approved, second)
    with pytest.raises(IntegrityError, match="T2 was written"), store.write() as tx:
        save(tx, replace(state, tasks=(approved, replace(second, status="cancelled"))))


@pytest.mark.sqlite(reason="RAISE in a trigger")
def test_a_save_writes_the_start_of_the_path_only_when_it_changed(store: Store, path: Path) -> None:
    state = replace(running("REQ-0001", pending("T1", MAYA)), round=2, path_from_round=2)
    with store.write() as tx:
        insert_instance(tx, publish(tx, purchase()), state)
    refuse = "BEGIN SELECT RAISE(ABORT, 'the route was written'); END"
    execute(
        path,
        f"CREATE TRIGGER route_update BEFORE UPDATE ON instance_routes {refuse}",
        f"CREATE TRIGGER route_delete BEFORE DELETE ON instance_routes {refuse}",
    )
    with store.write() as tx:
        save(tx, replace(state, round=3))
        assert load_instance(tx, state.id).state.path_from_round == 2

    execute(path, "DROP TRIGGER route_update", "DROP TRIGGER route_delete")
    with store.write() as tx:
        save(tx, replace(state, round=4, path_from_round=4))
        assert load_instance(tx, state.id).state.path_from_round == 4


def test_a_state_that_lost_a_task_is_refused(store: Store) -> None:
    state = running("REQ-0001", pending("T1", MAYA))
    with store.write() as tx:
        insert_instance(tx, publish(tx, purchase()), state)
    with pytest.raises(ValueError, match="T1"), store.write() as tx:
        save(tx, replace(state, tasks=()))
    with store.read() as tx:
        assert load_instance(tx, state.id).state == state


def test_instance_ids_count_up_past_four_digits(store: Store) -> None:
    """Also after requests that came into the database in another way, such as by a copy."""
    with store.write() as tx:
        version_id = publish(tx, purchase())
        assert next_instance_id(tx) == "REQ-0001"
    for taken, following in [
        ("REQ-0001", "REQ-0002"),
        ("REQ-9999", "REQ-10000"),
        ("REQ-10000", "REQ-10001"),
    ]:
        with store.write() as tx:
            insert_instance(tx, version_id, running(taken))
        store.initialize()
        with store.write() as tx:
            assert next_instance_id(tx) == following


def test_tasks_awaiting_a_user_are_listed_by_the_age_of_their_request(store: Store) -> None:
    done = replace(pending("T4", MAYA), status="approved", acted_by=MAYA)
    with store.write() as tx:
        version_id = publish(tx, purchase())
        for state in (
            running("REQ-10000", pending("T1", MAYA)),
            running("REQ-9999", pending("T2", MAYA, FIONA), pending("T3", MAYA, token="K2")),
            running("REQ-0001", done, pending("T5", FRANK, token="K2")),
        ):
            insert_instance(tx, version_id, state)
    with store.read() as tx:
        of_maya = [("REQ-9999", "T2"), ("REQ-9999", "T3"), ("REQ-10000", "T1")]
        assert tasks_awaiting(tx, MAYA, 3) == (of_maya, 3)
        assert tasks_awaiting(tx, MAYA, 1) == (of_maya[:1], 3)
        assert tasks_awaiting(tx, FRANK, 3) == ([("REQ-0001", "T5")], 1)
        assert tasks_awaiting(tx, DANA, 3) == ([], 0)
        assert instance_of_task(tx, TaskId("T3")) == "REQ-9999"


def find(store: Store, text: str) -> list[str]:
    with store.read() as tx:
        ids, total = find_instances(
            tx, ALICE, None, status=None, process_key=None, involvement=None, text=text, limit=50
        )
    assert total == len(ids)
    return [id_.removeprefix("REQ-000") for id_ in ids]


FORMS: list[dict[str, Scalar]] = [
    {"item": "Straße nach Łódź", "amount": 8000.0},
    {"item": "\u529e\u516c\u6905 \U0001f4ba", "rush": True},
    {"item": "50%_off \\ 'x'", "note": "nul\x00inside"},
    {"item": "ab", "note": "cd"},
    {"item": "İzmir ΌΣΟΣ"},
    {},
]
TEXTS = [
    "", "STRASSE", "ß", "łÓ", "00.", "8000.0", "\u516c", "\u6905 \U0001f4ba", "TRUE", "item",
    "%", "_o", "\\", "'x'", "\x00", "L\x00I", "bc", "b\nc", "bAc", "a", "A", "İ", "i̇z", "σος",
    "ΟΣ", "req-0001", "-", "q-0004a",
]  # fmt: skip


@pytest.mark.parametrize("text", TEXTS)
def test_a_search_finds_any_part_of_an_id_or_of_one_value_in_any_case(
    store: Store, text: str
) -> None:
    with store.write() as tx:
        version_id = publish(tx, purchase())
        for number, form in enumerate(FORMS, 1):
            insert_instance(tx, version_id, running(f"REQ-000{number}", form=form))
    expected = [
        str(number)
        for number, form in reversed(list(enumerate(FORMS, 1)))
        if any(text.casefold() in str(v).casefold() for v in (f"REQ-000{number}", *form.values()))
    ]
    assert find(store, text) == expected


def test_every_text_that_is_missing_is_added_however_many_there_are(
    store: Store, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.write() as tx:
        version_id = publish(tx, purchase())
        for number in range(1, 8):
            insert_instance(tx, version_id, running(f"REQ-{number:04d}", form={"item": "Desk"}))
    execute(path, "DELETE FROM instance_texts WHERE instance_id <> 'REQ-0004'")
    monkeypatch.setattr(texts, "ADDED_AT_ONCE", 2)
    store.initialize()
    assert len(find(store, "desk")) == 7


def test_no_folded_text_has_the_separator() -> None:
    assert [c for c in map(chr, range(sys.maxunicode + 1)) if SEPARATOR in c.casefold()] == []


def test_a_search_follows_the_form_when_it_changes(store: Store) -> None:
    state = running("REQ-0001", form={"item": "Desk"})
    with store.write() as tx:
        insert_instance(tx, publish(tx, purchase()), state)
    assert (find(store, "desk"), find(store, "chair")) == (["1"], [])
    with store.write() as tx:
        save(tx, replace(state, form={"item": "Chair"}))
    assert (find(store, "desk"), find(store, "chair")) == ([], ["1"])


def test_notifications_store_one_row_per_recipient(store: Store, path: Path) -> None:
    with store.write() as tx:
        insert_instance(tx, publish(tx, purchase()), running("REQ-0001"))
        events = [Notified("b", frozenset({MAYA, ALICE})), Notified("a", frozenset({MAYA}))]
        insert_notifications(tx, InstanceId("REQ-0001"), events)
        insert_notifications(tx, InstanceId("REQ-0001"), [])
    # The store has no function that reads notifications yet.
    with connected(path) as conn:
        rows = conn.execute(
            "SELECT instance_id, node_id, recipient_id FROM notifications ORDER BY id"
        )
        assert rows.fetchall() == [
            ("REQ-0001", "b", "alice"),
            ("REQ-0001", "b", "maya"),
            ("REQ-0001", "a", "maya"),
        ]


def test_a_returned_instance_can_be_continued_after_a_round_trip(store: Store) -> None:
    raw = load_example("equipment_request")
    defn = ValidatedDefinition(ProcessDefinition.model_validate(raw))
    form: dict[str, Scalar] = {"equipment": "laptop", "estimated_cost": 1800}
    with store.write() as tx:
        directory = load_directory(tx)
        state, _ = start(defn, directory, InstanceId("REQ-0001"), DANA, form)
        insert_instance(tx, publish(tx, defn.definition), state)
    [task] = [task for task in state.tasks if IVAN in task.candidates]

    for command in (
        Reject(task.id, IVAN, "Too expensive"),
        Resubmit(DANA, form | {"estimated_cost": 900}),
    ):
        state, _ = apply(defn, directory, state, command)
        with store.write() as tx:
            save(tx, state)
        with store.read() as tx:
            state = load_instance(tx, state.id).state
            waiting, _ = tasks_awaiting(tx, FIONA, 9)
        assert [instance_id for instance_id, _ in waiting] == (
            [] if state.status == "returned" else ["REQ-0001"]
        )
    assert (state.status, state.round, state.form["estimated_cost"]) == ("running", 2, 900)
    assert [task.status for task in state.tasks] == ["rejected", "cancelled", "pending", "pending"]


def test_a_transferred_task_survives_a_round_trip_and_the_next_round(store: Store) -> None:
    defn = ValidatedDefinition(purchase())
    form: dict[str, Scalar] = {"item": "Oscilloscope", "amount": 8000}
    with store.write() as tx:
        directory = load_directory(tx)
        state, _ = start(defn, directory, InstanceId("REQ-0001"), DANA, form)
        insert_instance(tx, publish(tx, defn.definition), state)
    task_id = state.tasks[0].id
    for command in (
        Transfer(task_id, MAYA, FRANK, "Yours"),
        Transfer(task_id, FRANK, INES),
        Reject(task_id, INES, "Too expensive"),
        Resubmit(DANA, form),
    ):
        state, _ = apply(defn, directory, state, command)
        with store.write() as tx:
            save(tx, state)
        with store.read() as tx:
            assert load_instance(tx, state.id).state == state
    path_of_the_task = (Handover(MAYA, FRANK, "Yours"), Handover(FRANK, INES))
    assert [task.handovers for task in state.tasks] == [path_of_the_task] * 2
    assert state.tasks[1].candidates == {INES}


def test_reminders_come_back_with_their_tasks_and_people(store: Store) -> None:
    both = [pending("T1", MAYA), pending("T2", FIONA, FRANK, token="K2")]
    first, second = InstanceId("REQ-0001"), InstanceId("REQ-0002")
    with store.write() as tx:
        version_id = publish(tx, purchase())
        insert_instance(tx, version_id, running(first, *both))
        insert_instance(tx, version_id, running(second, pending("T3", INES)))
        # Two at the same moment are still two.
        request = lock_instance(tx, first)
        sent = [insert_reminder(tx, request, NOW, tasks) for tasks in (both, both[:1])]
    with store.read() as tx:
        assert load_reminders(tx, first) == sent
        assert load_reminders(tx, second) == []
    assert [(one.at, one.task_ids, one.recipients) for one in sent] == [
        (NOW, {"T1", "T2"}, {MAYA, FIONA, FRANK}),
        (NOW, {"T1"}, {MAYA}),
    ]


def test_an_idempotency_key_belongs_to_one_user(store: Store) -> None:
    used = UsedKey("purchase_approval", {"amount": 8000.0, "rush": True}, InstanceId("REQ-0001"))
    with store.write() as tx:
        insert_instance(tx, publish(tx, purchase()), running("REQ-0001"))
        insert_key(tx, DANA, "k1", used)
    with store.read() as tx:
        assert find_key(tx, DANA, "k1") == used
        assert find_key(tx, MAYA, "k1") is find_key(tx, DANA, "k2") is None


# --- Confirmation tokens ---


def test_a_confirmation_token_round_trips_and_is_used_once(store: Store) -> None:
    token = ConfirmationToken("hash", MAYA, "print", NOW + timedelta(minutes=5))
    with store.write() as tx:
        insert_confirmation(tx, token)
        insert_confirmation(tx, replace(token, token_hash="untouched"))
    with store.write() as tx:
        assert find_confirmation(tx, "hash") == token
        assert find_confirmation(tx, "other") is None
        mark_confirmation_used(tx, "hash", NOW)
    with store.write() as tx:
        assert find_confirmation(tx, "hash") == replace(token, used_at=NOW)
        assert find_confirmation(tx, "untouched") == replace(token, token_hash="untouched")
        for spent in ("hash", "other"):
            with raises(ErrorCode.CONFIRMATION_INVALID):
                mark_confirmation_used(tx, spent, NOW + timedelta(minutes=1))
        assert find_confirmation(tx, "hash") == replace(token, used_at=NOW)


def test_a_confirmation_token_cannot_be_used_once_it_has_expired(store: Store) -> None:
    expiry = NOW + timedelta(minutes=5)
    with store.write() as tx:
        insert_confirmation(tx, ConfirmationToken("hash", MAYA, "print", expiry))
        with raises(ErrorCode.CONFIRMATION_INVALID):
            mark_confirmation_used(tx, "hash", expiry)
        mark_confirmation_used(tx, "hash", expiry - timedelta(microseconds=1))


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


@pytest.mark.parametrize(
    ("instance_id", "of_it", "of_others"),
    [
        ("REQ-1", ["REQ-1-T1", "REQ-1-T12", "req-1-t2", "REQ-1-T", "REQ-1-T%"], ["REQ-1-S9"]),
        ("REQ_1", ["REQ_1-T1", "req_1-T_"], ["REQ-1-T1", "REQX1-T1"]),
        ("REQ%1", ["REQ%1-T1"], ["REQ-1-T1", "REQ-001-T1", "REQ1-T1"]),
        ("REQ/1", ["REQ/1-T/"], ["REQ1-T1", "REQ//1-T1"]),
    ],
)
def test_the_log_of_a_request_has_the_refused_calls_on_its_tasks(
    store: Store, instance_id: str, of_it: list[str], of_others: list[str]
) -> None:
    longer = [f"{instance_id}0-T1", f"{instance_id}-U1", f"{instance_id}-", f"X{instance_id}-T1"]
    with store.write() as tx:
        for task_id in (*of_it, *of_others, *longer):
            insert_audit(tx, AuditEntry(NOW, DANA, "approve", "task", task_id, "denied"))
        for kind, target in (
            ("instance", instance_id),
            ("instance", f"{instance_id}-T1"),
            ("process", instance_id),
            ("process", f"{instance_id}-T1"),
        ):
            insert_audit(tx, AuditEntry(NOW, DANA, "look", kind, target, "ok"))
        rows, total = search_audit(
            tx, 50, instance_id=InstanceId(instance_id), actor=None, tool=None, outcome=None
        )
    assert [row.target_id for row in rows] == [instance_id, *reversed(of_it)]
    assert total == len(rows)


def test_datetimes_are_utc_on_the_way_out_and_never_naive_on_the_way_in(store: Store) -> None:
    local = NOW.astimezone(timezone(timedelta(hours=8)))
    with store.write() as tx:
        insert_audit(tx, AuditEntry(local, DANA, "t", None, None, "ok"))
        [entry] = list_audit(tx)
    assert entry.at == NOW
    assert entry.at.utcoffset() == timedelta(0)

    with pytest.raises(StatementError, match="naive"), store.write() as tx:
        insert_audit(tx, AuditEntry(NOW.replace(tzinfo=None), DANA, "t", None, None, "ok"))
