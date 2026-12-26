"""What PostgreSQL would do in another way than SQLite, if the tables and the driver let it."""

from uuid import uuid4

import pytest
from databases import Location, connected, execute
from definitions import purchase
from office import Office
from sqlalchemy import URL

from flowforge.store import Store, StoreBusy, list_audit, load_directory, process_names
from flowforge.store.schema import metadata

pytestmark = pytest.mark.postgres(reason="SQLite is the one that it is compared with")


def rows(location: Location, query: str) -> list[tuple[str, ...]]:
    with connected(location) as conn:
        return list(conn.execute(query).fetchall())


def test_no_index_and_no_foreign_key_is_lost_or_weaker(store: Store, path: Location) -> None:
    indexes = dict(
        rows(
            path,
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema()",
        )
    )
    for table in metadata.sorted_tables:
        for index in table.indexes:
            partial = index.dialect_options["sqlite"]["where"] is not None
            assert (" WHERE " in indexes[str(index.name)]) == partial, index.name
    found = (
        "FROM pg_constraint WHERE contype = 'f' AND connamespace = current_schema()::regnamespace"
    )
    wanted = [key for table in metadata.sorted_tables for key in table.foreign_key_constraints]
    assert len(rows(path, f"SELECT conname {found}")) == len(wanted)
    late = {name for [name] in rows(path, f"SELECT conname {found} AND condeferred")}
    assert late == {str(key.name) for key in wanted if key.use_alter} and len(late) == 3


def test_columns_have_the_order_and_the_range_that_they_have_in_sqlite(
    store: Store, path: Location
) -> None:
    columns = rows(
        path,
        "SELECT table_name || '.' || column_name, data_type, collation_name "
        "FROM information_schema.columns WHERE table_schema = current_schema()",
    )
    texts = {name: collation for name, type_, collation in columns if "char" in type_}
    assert len(texts) > 30 and set(texts.values()) == {"C"}
    types = {name: type_ for name, type_, _ in columns}
    assert types["audit_log.id"] == types["process_versions.id"] == "bigint"
    assert types["instances.form"] == "json", "jsonb would forget the order of the fields"


def test_process_keys_come_in_the_order_of_sqlite(empty_office: Office) -> None:
    for key in ("ita", "it_b"):
        empty_office.publish(purchase() | {"key": key})
    with empty_office.store.read() as tx:
        assert list(process_names(tx, unpublished=True)) == ["it_b", "ita"]


def test_new_rows_get_their_numbers_after_copied_ones(office: Office) -> None:
    office.buy()
    execute(
        office.path,
        "UPDATE audit_log_stats SET audit_id = audit_id + 5000",
        "UPDATE audit_log SET id = id + 5000",
        "UPDATE instances SET id = 'REQ-0041'",
    )
    again = Office(office.path)
    assert again.buy() == "REQ-0042"
    ids = [int(number) for [number] in rows(again.path, "SELECT id FROM audit_log ORDER BY id")]
    assert len(ids) == 4 and ids[0] > 5000


@pytest.mark.parametrize("odd", ["\0", "\uffff", "\ufffe", "\uffff\ufffe", "\0\uffff\uffff\0"])
def test_characters_that_postgresql_refuses_or_that_stand_for_them_come_back(
    office: Office, odd: str
) -> None:
    text = f"a{odd}b \\u0000 \\uffff c"
    office.buy(item=text)
    office.approve("maya", comment=text)
    seen = office.show("dana")
    assert (seen["form"]["item"], seen["tasks"][0]["comment"]) == (text, text)
    assert office.ok("dana", "search_requests", text=f"{odd}B")["total_matches"] == 1


def test_a_call_that_gets_no_connection_is_told_to_try_again(office: Office) -> None:
    assert isinstance(office.path, URL)
    role = f"test_{uuid4().hex}"
    execute(
        office.path,
        f"CREATE ROLE {role} LOGIN PASSWORD 'only-for-this-test' CONNECTION LIMIT 1 IN ROLE "
        "pg_read_all_data, pg_write_all_data",
    )
    try:
        limited = Store(office.path.set(username=role, password="only-for-this-test"))
        with limited.read() as tx:
            load_directory(tx)
            with pytest.raises(StoreBusy), limited.read() as another:
                load_directory(another)
    finally:
        execute(office.path, f"DROP ROLE {role}")


def test_a_target_of_any_length_gets_its_audit_row(office: Office) -> None:
    for tool, field, target in (
        ("get_instance", "instance_id", "REQ-" + "9" * 9000),
        ("approve_request", "task_id", f"REQ-{'9' * 9000}-T1"),
    ):
        assert not office.call("dana", tool, **{field: target})["ok"]
        with office.store.read() as tx:
            assert list_audit(tx)[-1].target_id == target
