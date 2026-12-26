"""`flowforge copy-to-postgres`: an SQLite file goes into an empty PostgreSQL database."""

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from databases import Location, connected, dump_file, environment, execute
from definitions import PURCHASE, purchase
from office import Office
from sqlalchemy import URL, select
from test_cli import flowforge

from flowforge.store import Store, begin_to_use_outbox, is_outbox_used, undelivered
from flowforge.store.schema import metadata

pytestmark = pytest.mark.postgres(reason="it is the target")


@pytest.fixture
def original(tmp_path: Path) -> Office:
    """A file with a row in most of the tables."""
    office = Office(tmp_path / "original.db")
    office.publish(purchase())
    form = {"item": "Straße\0", "amount": 8000}
    office.ok(
        "dana", "start_process_instance", process_key=PURCHASE, form=form, idempotency_key="a"
    )
    for _ in range(3):
        office.buy()
    office.ok("dana", "remind_approvers", instance_id="REQ-0002")
    office.transfer("maya", "marcus", "REQ-0002")
    office.approve("maya", "REQ-0001")
    office.reject("maya", "Too expensive", "REQ-0003")
    office.resubmit(instance_id="REQ-0003")
    office.call("dana", "publish_process", process_key=PURCHASE)  # refused
    return office


def copy(office: Office, target: Location, cwd: Path, **env: str) -> Any:
    assert isinstance(target, URL)
    url = target.render_as_string(hide_password=False)
    return flowforge(cwd, "copy-to-postgres", "--from", str(office.path), "--to", url, **env)


def rows(store: Store) -> dict[str, list[Any]]:
    with store.read() as tx:
        return {
            name: list(map(tuple, tx.execute(select(table).order_by(*table.primary_key))))
            for name, table in metadata.tables.items()
        }


def tables(location: Location) -> int:
    with connected(location) as conn:
        [[count]] = conn.execute(
            "SELECT count(*) FROM pg_tables WHERE schemaname = current_schema()"
        ).fetchall()
        return int(count)


def test_every_row_arrives_and_the_file_stays_as_it_was(
    original: Office, path: Location, tmp_path: Path
) -> None:
    assert isinstance(original.path, Path)
    before, right = dump_file(original.path), rows(original.store)
    result = copy(original, path, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "matched:      4\nmismatched:   0" in result.stdout
    assert rows(Store(path)) == right
    assert sum(map(bool, right.values())) >= 14
    assert dump_file(original.path) == before


def test_work_goes_on_in_the_copy(original: Office, path: Location, tmp_path: Path) -> None:
    result = copy(original, path, tmp_path)
    assert result.returncode == 0, result.stderr
    moved = Office(path)
    assert moved.buy() == "REQ-0005"
    assert moved.approve("maya", "REQ-0004")["status"] == "running"
    found = moved.ok("dana", "search_requests", text="STRASSE")["requests"]
    assert [one["instance_id"] for one in found] == ["REQ-0001"]


def test_the_target_can_come_from_the_environment(
    original: Office, path: Location, tmp_path: Path
) -> None:
    source = str(original.path)
    result = flowforge(tmp_path, "copy-to-postgres", "--from", source, **environment(path))
    assert result.returncode == 0 and "mismatched:   0" in result.stdout


def test_a_target_with_a_request_or_a_process_is_refused(
    original: Office, office: Office, tmp_path: Path
) -> None:
    before = office.dump()
    result = copy(original, office.path, tmp_path)
    assert result.returncode == 1 and "not empty: 'processes' has rows" in result.stderr
    assert "Nothing was copied" in result.stderr and "Traceback" not in result.stderr
    assert office.dump() == before


@pytest.mark.parametrize("used_by", [("file",), ("target",), ("file", "target")])
def test_a_worker_that_ever_ran_on_either_side_does_not_stop_a_copy(
    original: Office, path: Location, tmp_path: Path, used_by: tuple[str, ...]
) -> None:
    """The copy goes on writing for that worker, and every message that is left arrives."""
    target = Store(path)
    target.initialize()
    for side, store in (("file", original.store), ("target", target)):
        if side in used_by:
            with store.write() as tx:
                begin_to_use_outbox(tx)
    target.reset()
    original.approve("maya", "REQ-0004")
    original.approve("fiona", "REQ-0004")  # which notifies
    with original.store.read() as tx:
        waiting = undelivered(tx, 10)
    assert bool(waiting[0]) == ("file" in used_by)

    result = copy(original, path, tmp_path)
    assert result.returncode == 0, result.stderr
    with target.read() as tx:
        assert is_outbox_used(tx)
        assert undelivered(tx, 10) == waiting


def test_a_database_of_something_else_is_refused_and_gets_no_table(
    original: Office, path: Location, tmp_path: Path
) -> None:
    execute(path, "CREATE TABLE invoices (id integer)")
    result = copy(original, path, tmp_path)
    assert result.returncode == 1 and "'invoices'" in result.stderr
    assert tables(path) == 1


def test_a_copy_that_fails_leaves_the_target_empty(
    original: Office, path: Location, tmp_path: Path
) -> None:
    execute(original.path, "INSERT INTO tokens VALUES ('REQ-0404', 't', 0, 'n', 'f')")
    result = copy(original, path, tmp_path)
    assert result.returncode == 1 and "Nothing was copied" in result.stderr
    assert "Traceback" not in result.stderr
    assert tables(path) == 0
    execute(original.path, "DELETE FROM tokens WHERE instance_id = 'REQ-0404'")
    assert copy(original, path, tmp_path).returncode == 0, "and it can be tried again"


def test_a_file_from_an_older_version_can_be_copied(
    original: Office, path: Location, tmp_path: Path
) -> None:
    execute(original.path, "DROP TABLE audit_log_stats", "DROP TABLE outbox")
    execute(original.path, "DROP TABLE instance_texts")
    result = copy(original, path, tmp_path)
    assert result.returncode == 0 and "mismatched:   0" in result.stdout
    assert Office(path).ok("dana", "search_requests", text="strasse")["total_matches"] == 1


@pytest.mark.parametrize("kind", ["missing", "other"])
def test_a_file_that_is_no_database_of_flowforge_is_refused(
    path: Location, tmp_path: Path, kind: str
) -> None:
    file = tmp_path / "some.db"
    if kind == "other":
        with sqlite3.connect(file) as conn:
            conn.execute("CREATE TABLE invoices (id integer)")
    result = flowforge(tmp_path, "copy-to-postgres", "--from", str(file), **environment(path))
    assert result.returncode == 1 and "Traceback" not in result.stderr
    assert "no file" in result.stderr or "not a database of flowforge" in result.stderr
    assert tables(path) == 0 and file.exists() == (kind == "other")


def test_a_wrong_url_is_never_repeated(original: Office, path: Location, tmp_path: Path) -> None:
    for url in ("mysql://dana:secret@localhost/x", "secret"):
        result = flowforge(tmp_path, "copy-to-postgres", "--from", str(original.path), "--to", url)
        assert result.returncode == 1 and "secret" not in result.stderr + result.stdout
        assert "--to is not the URL of a PostgreSQL database" in result.stderr
