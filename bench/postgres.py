"""The same functions of store/ on SQLite and on PostgreSQL, with the same rows:
python -m bench.postgres --url postgresql+psycopg://...

Copies a seeded dataset into PostgreSQL and asks both databases the same questions. Exits 1 when an
answer differs. It also shows the times. The tests cover the rest: pytest --postgres.

It resets the database that --url names, so nobody else may need that one.
"""

import argparse
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from sqlalchemy import delete, insert, make_url, select, text

from bench.dataset import deleted_afterwards, refusals_as_exit
from bench.load import holders, with_requests
from bench.seed import add_seed_options, make_from, say
from flowforge import store
from flowforge.core.directory import UserId
from flowforge.core.state import InstanceId
from flowforge.store import Store, Tx
from flowforge.store.schema import audit_log, metadata

COPIED_AT_ONCE = 5000


def copy(source: Store, target: Store) -> None:
    target.reset()
    with source.read() as rows_from, target.write() as rows_to:
        for table in reversed(metadata.sorted_tables):
            rows_to.execute(delete(table))
        for table in metadata.sorted_tables:
            found = rows_from.execute(select(table).execution_options(yield_per=COPIED_AT_ONCE))
            for rows in found.mappings().partitions():
                rows_to.execute(insert(table), [dict(row) for row in rows])
    target.initialize()  # new rows get their numbers after the copied ones
    with target.write() as tx:
        tx.execute(text("ANALYZE"))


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


def timed(database: Store, ask: Callable[[Tx], object]) -> tuple[object, float]:
    """The first answer, and the milliseconds of the fastest of three calls."""
    answers, times = [], []
    for _ in range(3):
        with database.preview() as tx:
            began = time.perf_counter()
            answers.append(ask(tx))
            times.append((time.perf_counter() - began) * 1000)
    return answers[0], min(times)


def shown(answer: object) -> str:
    whole = str(answer)
    return whole if len(whole) <= 200 else f"{whole[:200]}..."


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.postgres", description=__doc__)
    parser.add_argument("--url", required=True, type=make_url, help="of a database that is reset")
    add_seed_options(parser)
    parser.set_defaults(scale=0.05)
    options = parser.parse_args()
    postgres = Store(options.url)
    differences = 0
    with refusals_as_exit(), deleted_afterwards(make_from(options, None), options.keep) as dataset:
        sqlite = dataset.store()
        sqlite.initialize()
        say("Copying")
        copy(sqlite, postgres)
        with postgres.read() as tx:
            print(tx.scalar(text("SELECT version()")), f"scale {options.scale:g}\n")
        with sqlite.read() as tx:
            asked = questions(tx)
        for name, ask in asked.items():
            right, here = timed(sqlite, ask)
            answer, there = timed(postgres, ask)
            print(
                f"{'same' if answer == right else 'DIFFERENT':10} {name}: "
                f"SQLite {here:.1f} ms, PostgreSQL {there:.1f} ms"
            )
            if answer != right:
                differences += 1
                print(f"  SQLite {shown(right)}\n  PostgreSQL {shown(answer)}")
    sys.exit(1 if differences else 0)


if __name__ == "__main__":
    main()
