"""What PostgreSQL would do in another way than SQLite, if the tables and the driver let it."""

import pytest
from databases import Location, connected, execute
from definitions import purchase
from office import Office

from flowforge.store import Store, list_audit, process_names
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


def test_a_nul_character_comes_back(office: Office) -> None:
    item = "a\0b \\u0000 c"
    office.buy(item=item)
    assert office.show("dana")["form"]["item"] == item


def test_a_target_of_any_length_gets_its_audit_row(office: Office) -> None:
    for tool, field, target in (
        ("get_instance", "instance_id", "REQ-" + "9" * 9000),
        ("approve_request", "task_id", f"REQ-{'9' * 9000}-T1"),
    ):
        assert not office.call("dana", tool, **{field: target})["ok"]
        with office.store.read() as tx:
            assert list_audit(tx)[-1].target_id == target
