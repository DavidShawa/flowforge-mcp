"""What of store/ runs on PostgreSQL: python -m bench.postgres --url postgresql+psycopg://...

Creates the schema of the product there, copies a small dataset into it, and calls the functions of
store/ on both databases. A check fails when PostgreSQL refuses it or gives another answer. Nothing
in src/ supports PostgreSQL. This only shows what a port has to change.

The driver is no dependency of this project, so start it with uv run --with "psycopg[binary]".
It drops the schema `public` first, so --url has to name a database that nobody needs.
"""

import argparse
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

from sqlalchemy import Connection, Engine, create_engine, func, insert, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.schema import AddConstraint, CreateIndex, CreateTable, ForeignKeyConstraint
from sqlalchemy.sql.functions import Function

from bench.dataset import deleted_afterwards, refusals_as_exit
from bench.load import holders, with_requests
from bench.seed import add_seed_options, make_from, say
from flowforge import store
from flowforge.core.directory import UserId
from flowforge.core.state import InstanceId
from flowforge.store import AuditEntry, Tx, texts
from flowforge.store.schema import audit_log, instances, metadata, tasks

ENTRY = AuditEntry(datetime(2026, 12, 24, tzinfo=UTC), UserId("alice"), "probe", None, None, "ok")
translated = False  # whether the functions and the upsert of SQLite get their PostgreSQL names

NAMES = {
    "instr": "strpos",
    "json_object": "json_build_object",
    "json_array": "json_build_array",
}


@compiles(Function, "postgresql")
def _function(element: Function[Any], compiler: Any, **options: Any) -> str:
    values = compiler.process(element.clauses, **options)
    match element.name:
        case "json" if translated:
            return f"CAST({values} AS json)"
        case "json_each" if translated:
            return f"json_array_elements_text(CAST({values} AS json))"
        case "json_group_array" if translated:  # as text, or the driver decodes it
            return f"coalesce(CAST(json_agg({values}) AS text), '[]')"
        case name if translated and name in NAMES:
            return f"{NAMES[name]}({values})"
    return str(compiler.visit_function(element, **options))


@dataclass(frozen=True)
class Check:
    name: str
    result: str  # "same", "different", "refused", or what was seen
    detail: str = ""


def reason(error: Exception) -> str:
    return str(getattr(error, "orig", None) or error).strip().splitlines()[0]


@contextmanager
def undone(engine: Engine) -> Iterator[Tx]:
    with Session(engine) as tx:
        yield tx
        tx.rollback()


# --- The schema ---


def create(postgres: Engine) -> list[Check]:
    """As store/database.py does it, one statement at a time."""
    checks = []
    with postgres.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
        for table in metadata.sorted_tables:
            conn.execute(CreateTable(table, if_not_exists=True))
            for index in sorted(table.indexes, key=lambda index: str(index.name)):
                conn.execute(CreateIndex(index, if_not_exists=True))
    wanted = {str(c.name) for c in cyclic()}
    with postgres.connect() as conn:
        there = set(conn.scalars(text("SELECT conname FROM pg_constraint WHERE contype = 'f'")))
        listed = conn.execute(text("SELECT indexname, indexdef FROM pg_indexes"))
        indexes = {row.indexname: row.indexdef for row in listed}
    lost = sorted(wanted - there)
    checks.append(Check("foreign keys that form a cycle", "missing" if lost else "same", str(lost)))
    partial = [
        str(index.name)
        for table in metadata.sorted_tables
        for index in table.indexes
        if index.dialect_options["sqlite"]["where"] is not None
    ]
    whole = sorted(name for name in partial if " WHERE " not in indexes[name])
    checks.append(Check("partial indexes", "not partial" if whole else "same", str(whole)))
    checks.append(attempt("trigger for outdated texts", postgres, texts.drop_outdated_texts))
    return checks


def cyclic() -> list[ForeignKeyConstraint]:
    return [
        constraint
        for table in metadata.sorted_tables
        for constraint in table.foreign_key_constraints
        if constraint.use_alter
    ]


def attempt(name: str, engine: Engine, act: Callable[[Connection], object]) -> Check:
    with engine.connect() as conn:
        try:
            seen = act(conn)
        except DBAPIError as error:
            return Check(name, "refused", reason(error))
        finally:
            conn.rollback()
    return Check(name, "runs", "" if seen is None else str(seen))


def copy(sqlite: Engine, postgres: Engine) -> None:
    with sqlite.connect() as source, postgres.begin() as target:
        for table in metadata.sorted_tables:
            for rows in source.execute(select(table)).mappings().partitions(5000):
                target.execute(insert(table), [dict(row) for row in rows])
        for constraint in cyclic():  # after the rows, because they refer to each other
            target.execute(AddConstraint(constraint))
        target.execute(text("ANALYZE"))


# --- The functions of store/, with the same arguments on both ---


def questions(tx: Tx) -> dict[str, Callable[[Tx], object]]:
    busiest = holders(tx)[0]
    applicant = with_requests(tx)[0]
    [own, *_], _ = store.find_instances(tx, applicant, applicant, **anything(), limit=1)
    ids, _ = store.newest_instances(tx, 50)
    refused = tx.scalars(
        select(audit_log.c.target_id).where(audit_log.c.target_type == "task").limit(1)
    ).one()
    request = InstanceId(refused.rpartition("-T")[0])

    def found(viewer: UserId | None, **more: Any) -> Callable[[Tx], object]:
        by = viewer or UserId("alice")
        return lambda tx: store.find_instances(tx, by, viewer, **(anything() | more), limit=20)

    def saved(tx: Tx) -> object:
        record = store.load_instance(tx, own)
        store.save_instance(tx, replace(record.state, form={"item": "Straße"}))
        return store.load_instance(tx, own).state

    return {
        "load_directory": store.load_directory,
        "process_names": lambda tx: list(store.process_names(tx, unpublished=True)),
        "newest_instances": lambda tx: store.newest_instances(tx, 50),
        "next_instance_id": store.next_instance_id,
        "load_instances": lambda tx: store.load_instances(tx, ids),
        "load_notifications": lambda tx: store.load_notifications(tx, ids),
        "load_reminders_of": lambda tx: store.load_reminders_of(tx, ids),
        "is_visible": lambda tx: store.is_visible(tx, own, applicant),
        "tasks_awaiting": lambda tx: store.tasks_awaiting(tx, busiest, 50),
        "find_instances, admin, text": found(None, text="scope"),
        "find_instances, applicant, text": found(applicant, text="scope"),
        "find_instances, waiting_for_me": found(busiest, involvement="waiting_for_me"),
        "find_instances, acted_on_by_me": found(busiest, involvement="acted_on_by_me"),
        "find_instances, running": found(applicant, status="running"),
        "search_audit, one request": lambda tx: store.search_audit(
            tx, 50, instance_id=request, actor=None, tool=None, outcome=None
        ),
        "search_audit, denied": lambda tx: store.search_audit(
            tx, 50, instance_id=None, actor=None, tool=None, outcome="denied"
        ),
        "recent_decisions": lambda tx: store.recent_decisions(
            tx, busiest, "purchase_approval", "finance_review", besides=own, limit=5
        ),
        "recent_decisions, none": lambda tx: store.recent_decisions(
            tx, busiest, "purchase_approval", "no_such_step", besides=own, limit=5
        ),
        "save_instance": saved,
    }


def anything() -> dict[str, Any]:
    return {"status": None, "process_key": None, "involvement": None, "text": ""}


def compare(sqlite: Engine, postgres: Engine) -> list[Check]:
    checks = []
    with undone(sqlite) as tx:
        asked = questions(tx)
    for name, ask in asked.items():
        right, here = timed(sqlite, ask)
        try:
            with patch.object(texts, "sqlite", postgresql if translated else sqlite_dialect):
                answer, there = timed(postgres, ask)
        except (DBAPIError, TypeError, AttributeError) as error:
            checks.append(Check(name, "refused", reason(error)))
            continue
        same = answer == right
        detail = f"SQLite {here:.1f} ms, PostgreSQL {there:.1f} ms"
        if not same:
            detail += f". SQLite {shown(right)}, PostgreSQL {shown(answer)}"
        checks.append(Check(name, "same" if same else "different", detail))
    return checks


def timed(engine: Engine, ask: Callable[[Tx], object]) -> tuple[object, float]:
    """The answer, and the milliseconds of the fastest of three calls."""
    times = []
    for _ in range(3):
        with undone(engine) as tx:
            began = time.perf_counter()
            answer = ask(tx)
            times.append((time.perf_counter() - began) * 1000)
    return answer, min(times)


def shown(answer: object) -> str:
    whole = str(answer)
    return whole if len(whole) <= 200 else f"{whole[:200]}..."


# --- Order, values, ids and locks ---


def details(postgres: Engine) -> list[Check]:
    words = "(VALUES ('it_b'), ('ita'), ('B'), ('a')) AS words(word)"
    asked = {
        "collation": "SELECT datcollate FROM pg_database WHERE datname = current_database()",
        "it_b, ita, B and a in order": f"SELECT string_agg(word, ' ' ORDER BY word) FROM {words}",
        "the same in the order of SQLite": (
            f"""SELECT string_agg(word, ' ' ORDER BY word COLLATE "C") FROM {words}"""
        ),
        "type of audit_log.id": (
            "SELECT data_type || ', ' || column_default FROM information_schema.columns "
            "WHERE table_name = 'audit_log' AND column_name = 'id'"
        ),
        "type of a JSON value in Python": "SELECT json_agg(id) FROM departments",
        "json_agg of no rows": "SELECT json_agg(id) FROM departments WHERE id = ''",
        "DISTINCT on a JSON column": "SELECT DISTINCT form FROM instances",
        "BEGIN IMMEDIATE": "BEGIN IMMEDIATE",
        "PRAGMA data_version": "PRAGMA data_version",
    }

    def answer_to(sql: str) -> Callable[[Connection], object]:
        def ask(conn: Connection) -> object:
            answer = conn.exec_driver_sql(sql).scalar()
            return answer if isinstance(answer, str) else type(answer).__name__

        return ask

    def with_nul(conn: Connection) -> None:
        conn.execute(update(tasks).values(comment="a\0b"))

    def next_row(conn: Connection) -> None:
        store.insert_audit(Session(conn), ENTRY)

    return [
        *(attempt(name, postgres, answer_to(sql)) for name, sql in asked.items()),
        attempt("a text with a NUL character", postgres, with_nul),
        attempt("next audit row after copied rows", postgres, next_row),
    ]


def restart_ids(postgres: Engine) -> None:
    """What a copy of the rows has to do as well."""
    with postgres.begin() as conn:
        for table in metadata.sorted_tables:
            if table.autoincrement_column is not None:
                conn.execute(
                    text(
                        f"SELECT setval(pg_get_serial_sequence('{table.name}', 'id'), "
                        f"(SELECT coalesce(max(id), 1) FROM {table.name}))"
                    )
                )


def races(postgres: Engine) -> list[Check]:
    """Two transactions take turns, as two calls would that no BEGIN IMMEDIATE keeps apart."""
    checks = []
    task = select(tasks.c.id, tasks.c.instance_id).where(tasks.c.status == "pending").limit(1)
    with postgres.connect() as one, postgres.connect() as two:
        id_, request = one.execute(task).one()
        status = select(tasks.c.status).where(tasks.c.id == id_)
        seen = [one.scalar(status), two.scalar(status)]
        approve = update(tasks).where(tasks.c.id == id_)
        one.execute(approve.values(status="approved", acted_by="fiona"))
        one.commit()
        two.execute(approve.values(status="approved", acted_by="frank"))
        two.commit()
        by = one.scalar(select(tasks.c.acted_by).where(tasks.c.id == id_))
        checks.append(
            Check("two approvals of one task", "both win", f"both saw {seen}, stored: {by}")
        )
        one.execute(approve.values(status="pending", acted_by=None))
        one.commit()

        lock = select(instances.c.id).where(instances.c.id == request)
        one.execute(lock.with_for_update())
        try:
            two.execute(lock.with_for_update(nowait=True))
        except DBAPIError as error:
            checks.append(Check("the same with FOR UPDATE", "kept apart", reason(error)))
        one.rollback()
        two.rollback()

        ids = [store.next_instance_id(Session(conn)) for conn in (one, two)]
        checks.append(Check("next_instance_id in two transactions", "the same id", str(ids)))
        one.rollback()
        two.rollback()

        first, second = (_logged(conn) for conn in (one, two))
        two.commit()
        with postgres.connect() as reader:
            newest = reader.scalar(select(func.max(audit_log.c.id)))
            there = reader.scalar(select(func.count()).where(audit_log.c.id == first))
        one.commit()
        checks.append(
            Check(
                "a reader of the log after the second of two commits first",
                "a gap",
                f"ids {first} and {second}. The newest is {newest}, rows with {first}: {there}",
            )
        )
    return checks


def _logged(conn: Connection) -> int:
    store.insert_audit(Session(conn), ENTRY)
    id_: int = conn.execute(
        text("SELECT currval(pg_get_serial_sequence('audit_log', 'id'))")
    ).scalar_one()
    return id_


def starts_at_once(postgres: Engine) -> Check:
    """Five processes create the tables of an empty database, as five stdio servers do."""
    rounds, failed = 10, []
    tables = [CreateTable(table, if_not_exists=True) for table in metadata.sorted_tables]
    for _ in range(rounds):
        with postgres.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS probe CASCADE"))
            conn.execute(text("CREATE SCHEMA probe"))
        ready = threading.Barrier(5)

        def start(ready: threading.Barrier = ready) -> None:
            try:
                with postgres.connect() as conn:
                    conn.execute(text("SET LOCAL search_path TO probe"))
                    ready.wait()
                    for table in tables:
                        conn.execute(table)
                    conn.commit()
            except DBAPIError as error:
                failed.append(reason(error))

        threads = [threading.Thread(target=start) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    with postgres.begin() as conn:
        conn.execute(text("DROP SCHEMA probe CASCADE"))
    detail = f"{len(failed)} of {rounds * 5} starts failed: {sorted(set(failed))}"
    return Check("five first starts at once", "refused" if failed else "runs", detail)


def main() -> None:
    global translated
    parser = argparse.ArgumentParser(prog="python -m bench.postgres", description=__doc__)
    parser.add_argument("--url", required=True, help="of a database that is emptied")
    add_seed_options(parser)
    parser.set_defaults(scale=0.05)
    options = parser.parse_args()
    postgres = create_engine(options.url)
    report: dict[str, list[Check]] = {}
    with refusals_as_exit(), deleted_afterwards(make_from(options, None), options.keep) as dataset:
        dataset.store().initialize()
        sqlite = create_engine(f"sqlite:///{dataset.database}")
        report["schema"] = create(postgres)
        say("Copying")
        copy(sqlite, postgres)
        report["functions of store/, as they are"] = compare(sqlite, postgres)
        translated = True
        postgres.clear_compiled_cache()
        report["the same, with the names of the SQL functions translated"] = compare(
            sqlite, postgres
        )
        report["details"] = details(postgres)
        restart_ids(postgres)
        report["two transactions"] = [*races(postgres), starts_at_once(postgres)]
        sqlite.dispose()
    with postgres.connect() as conn:
        print(conn.scalar(text("SELECT version()")), f"scale {options.scale:g}")
    for part, checks in report.items():
        print(f"\n{part}")
        for check in checks:
            print(f"  {check.result:12} {check.name}{f': {check.detail}' if check.detail else ''}")


if __name__ == "__main__":
    main()
