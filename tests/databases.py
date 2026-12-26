"""The database of a test: a new SQLite file, or with `pytest --postgres` a new schema in the
PostgreSQL database that FLOWFORGE_TEST_POSTGRES_URL names. Other tests can use that database at the
same time, because each one only sees its own schema."""

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import URL, make_url

from flowforge.store.schema import metadata

Location = Path | URL
NewDatabase = Callable[[Path], Location]
TEST_URL = "FLOWFORGE_TEST_POSTGRES_URL"
CONNECTIONS = 200  # for the three groups that scripts/check runs side by side, with room to spare


@contextmanager
def connected(location: Location) -> Iterator[Any]:
    """A connection of the driver, past everything in store/. Commits at the end."""
    if isinstance(location, Path):
        with closing(sqlite3.connect(location)) as conn, conn:
            yield conn
    else:
        import psycopg

        address = location.set(drivername="postgresql").render_as_string(hide_password=False)
        with psycopg.connect(address) as conn:
            # No foreign keys, as SQLite has it for a connection that does not ask for them.
            conn.execute("SET session_replication_role = replica")
            yield conn


@contextmanager
def held(location: Location) -> Iterator[None]:
    """Meanwhile everybody can read, and nobody can write."""
    with connected(location) as conn:
        if isinstance(location, Path):
            conn.execute("BEGIN IMMEDIATE")
        else:
            conn.execute(f"LOCK TABLE {', '.join(metadata.tables)} IN EXCLUSIVE MODE")
        yield
        conn.rollback()


def has_writer(location: Location) -> bool:
    """Whether someone holds a lock to change a request."""
    if isinstance(location, Path):
        with closing(sqlite3.connect(location, timeout=0, isolation_level=None)) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                return True
            return False
    with connected(location) as conn:
        rows = conn.execute(
            "SELECT 1 FROM pg_locks WHERE relation = 'instances'::regclass "
            "AND mode IN ('RowShareLock', 'RowExclusiveLock')"
        )
        return bool(rows.fetchall())


def refuse_ok_rows(location: Location) -> None:
    """From now on, no successful call gets its audit row."""
    if isinstance(location, Path):
        refusal = "BEGIN SELECT RAISE(ABORT, 'disk trouble'); END"
    else:
        execute(
            location,
            "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN RAISE 'disk trouble'; END $$",
        )
        refusal = "EXECUTE FUNCTION refuse()"
    execute(
        location,
        "CREATE TRIGGER no_ok_rows BEFORE INSERT ON audit_log "
        f"{'' if isinstance(location, Path) else 'FOR EACH ROW '}WHEN (NEW.outcome = 'ok') "
        f"{refusal}",
    )


def accept_ok_rows(location: Location) -> None:
    on = "" if isinstance(location, Path) else " ON audit_log"
    execute(location, f"DROP TRIGGER no_ok_rows{on}")


def execute(location: Location, *statements: str) -> None:
    with connected(location) as conn:
        for statement in statements:
            conn.execute(statement)


def dump(location: Location) -> list[str]:
    """Every row that is stored, with its table in front, in an order that depends on nothing
    else."""
    with connected(location) as conn:
        listed = (
            "SELECT name FROM sqlite_schema WHERE type = 'table'"
            if isinstance(location, Path)
            else "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
        )
        return [
            f"{name}: {row}"
            for [name] in sorted(conn.execute(listed).fetchall())
            for row in sorted(map(repr, conn.execute(f"SELECT * FROM {name}").fetchall()))
        ]


def dump_file(path: Path) -> list[str]:
    """An SQLite file with its schema, whatever tables it has."""
    with closing(sqlite3.connect(path)) as conn:
        return list(conn.iterdump())


def environment(location: Location) -> dict[str, str]:
    """What makes the command use this database, whatever the shell of the developer names."""
    if isinstance(location, Path):
        return {"FLOWFORGE_DB": str(location), "FLOWFORGE_DATABASE_URL": ""}
    return {"FLOWFORGE_DATABASE_URL": location.render_as_string(hide_password=False)}


def sqlite_file(directory: Path) -> Location:
    return directory / "flowforge.db"


# What the tests use of SQLite to damage a stored JSON value or to number rows.
_PATH = r"string_to_array(regexp_replace(substr($2, 3), '\[(\d+)\]', '.\1', 'g'), '.')"
AS_IN_SQLITE = [
    *(
        f"json_set(json, text, {type_}) RETURNS json "
        f"RETURN jsonb_set($1::jsonb, {_PATH}, to_jsonb($3))::json"
        for type_ in ("text", "integer", "json")
    ),
    "json_insert(json, text, json) RETURNS json RETURN jsonb_insert($1::jsonb, "
    "ARRAY[substr(replace($2, '[#]', ''), 3), '-1'], $3::jsonb, true)::json",
    f"json_remove(json, text) RETURNS json RETURN ($1::jsonb #- {_PATH})::json",
    f"json_extract(json, text) RETURNS boolean RETURN ($1::jsonb #>> {_PATH})::boolean",
    r"printf(text, integer) RETURNS text RETURN replace($1, substring($1 FROM '%0\dd'), "
    r"lpad($2::text, substring($1 FROM '%0(\d)d')::integer, '0'))",
]


@contextmanager
def postgres_schemas() -> Iterator[NewDatabase]:
    server = make_url(os.environ[TEST_URL]).set(drivername="postgresql+psycopg")
    with connected(server) as conn:
        [allowed] = conn.execute("SELECT current_setting('max_connections')::integer").fetchone()
    if allowed < CONNECTIONS:
        pytest.exit(
            f"The server of {TEST_URL} allows {allowed} connections, and the tests need "
            f"{CONNECTIONS}. Start it with: postgres -c max_connections=300",
            returncode=pytest.ExitCode.USAGE_ERROR,
        )
    made: list[URL] = []

    def new(_directory: Path) -> Location:
        name = f"test_{uuid4().hex}"
        functions = (f"CREATE FUNCTION {name}.{function}" for function in AS_IN_SQLITE)
        execute(server, f"CREATE SCHEMA {name}", *functions)
        # The name of the application tells which connections belong to the test.
        own = {"options": f"-csearch_path={name}", "application_name": name}
        made.append(server.update_query_dict(own))
        return made[-1]

    try:
        yield new
    finally:
        for location in made:
            drop(location)


def drop(location: Location) -> None:
    """Also closes the connections that are left, because a server has only so many. Nothing happens
    when it was done before."""
    if isinstance(location, URL):
        name = location.query["application_name"]
        execute(
            location.set(query={}),
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            f"WHERE application_name = '{name}'",
            f"DROP SCHEMA IF EXISTS {name} CASCADE",
        )


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--postgres",
        action="store_true",
        help=f"run the tests that need a database, on the PostgreSQL that {TEST_URL} names",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "sqlite(reason): what it tests is only there on SQLite")
    config.addinivalue_line("markers", "postgres(reason): what it tests is only on PostgreSQL")
    if config.getoption("--postgres") and not os.environ.get(TEST_URL):
        raise pytest.UsageError(f"--postgres needs {TEST_URL}")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    on_postgres = config.getoption("--postgres")
    other = "sqlite" if on_postgres else "postgres"
    selected, left_out = [], []
    for item in items:
        needs_one = "new_database" in getattr(item, "fixturenames", ())
        fits = item.get_closest_marker(other) is None and (needs_one or not on_postgres)
        (selected if fits else left_out).append(item)
    config.hook.pytest_deselected(items=left_out)
    items[:] = selected
