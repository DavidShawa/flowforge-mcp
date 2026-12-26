"""Copies a whole SQLite file into an empty PostgreSQL database."""

from collections.abc import Callable

from sqlalchemy import Table, delete, insert, inspect, select, text

from flowforge.store.backends import SURVIVES_RESET, insert_if_new
from flowforge.store.database import Store, Tx
from flowforge.store.schema import departments, instance_texts, metadata, users

COPIED_AT_ONCE = 5_000  # rows, which bounds the memory
SEEDED = {departments, users}  # every new database has these rows
REBUILT = {instance_texts}
# Not data that someone could lose, but word that a worker has an outside system to tell. The copy
# has it when either side has it: a worker may still run on the target, or move there with the file.
MERGED = {table for table in metadata.sorted_tables if SURVIVES_RESET in table.info}


class NotCopied(Exception):
    """The message says why. Both databases have the rows that they had."""


def copy_all(source: Store, target: Store, tell: Callable[[str, int], None]) -> None:
    """Calls `tell` with each table and the number of its rows. Raises NotCopied.

    All rows come from one state of the source. The tables and the rows arrive in one transaction,
    so a copy that does not reach its end leaves nothing behind.
    """
    with source.read() as original:
        there = _tables(original)
        if not {"audit_log", "instances"} <= there:
            raise NotCopied("The file is not a database of flowforge.")
        with target.write() as tx:
            _check_empty(tx)
            target.complete(tx)  # makes the tables
            tx.execute(text(f"LOCK TABLE {', '.join(metadata.tables)} IN EXCLUSIVE MODE"))
            _check_empty(tx)  # a server can have begun to use it in between
            for table in (users, departments):
                tx.execute(delete(table))
            for table in metadata.sorted_tables:
                # An older file lacks a table when nothing that it is for has happened there.
                if table.name in there and table not in REBUILT:
                    tell(table.name, _copy(original, tx, table))
            target.complete(tx)
            tx.execute(text("ANALYZE"))


def _tables(tx: Tx) -> set[str]:
    return set(inspect(tx.connection()).get_table_names())


def _check_empty(tx: Tx) -> None:
    there = _tables(tx)
    if others := sorted(there - metadata.tables.keys()):
        raise NotCopied(
            f"The target has tables of something else, such as '{others[0]}'. Name a new database."
        )
    for table in metadata.sorted_tables:
        if table.name not in there or table in SEEDED | MERGED:
            continue
        if tx.execute(select(table).limit(1)).all():
            raise NotCopied(
                f"The target is not empty: '{table.name}' has rows. Name a new database, or delete "
                "everything in this one with: flowforge reset"
            )


def _copy(original: Tx, tx: Tx, table: Table) -> int:
    copied = 0
    found = original.execute(select(table).execution_options(yield_per=COPIED_AT_ONCE))
    for rows in found.mappings().partitions():
        if table in MERGED:
            for row in rows:
                insert_if_new(tx, table, **row)
        else:
            tx.execute(insert(table), [dict(row) for row in rows])
        copied += len(rows)
    return copied
