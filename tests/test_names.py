"""What people are shown about a database never has a secret in it."""

import pytest
from sqlalchemy import make_url

from flowforge.__main__ import postgres_url
from flowforge.store import Store

SECRET = "hunter2"


def shown(written: str) -> str:
    """What the commands print of this URL: the name of the database, or the complaint."""
    try:
        return Store(postgres_url(written, "FLOWFORGE_DATABASE_URL")).name
    except SystemExit as refusal:
        return str(refusal)


@pytest.mark.parametrize(
    "rest",
    [
        "postgres:hunter2@host/db",
        "postgres@host/db?password=hunter2",
        "postgres:other@host/db?password=hunter2&sslpassword=hunter2",
        "host/db?user=postgres&password=hunter2&options=-csearch_path%3Dhunter2",
        "/db?host=host&PASSWORD=hunter2",
        "postgres:p@hunter2@host/db",
        "postgres:p@x/hunter2@host/db",
        "postgres:p@x/y?hunter2@host/db",
        "postgres:p/hunter2?x@host/db",
        "/host=host password=hunter2 dbname=db",
        "/db;password=hunter2",
        "/db#password=hunter2",
        # One @, but the password begins before it, and the rest of it stands where the host does.
        "host:5432/db?password=a@hunter2/bar",
        "host/db?password=a@hunter2/bar",
        "postgres:p/x@hunter2/db",
        "postgres:p?x@hunter2/db",
        "postgres:p#x@hunter2/db",
        "postgres:p@hunter2",
        "postgres@hunter2/",
        "postgres:pass word@host/hunter2 x",
        # libpq takes a whole address as the name of a database.
        "postgres@127.0.0.1:55432/x?dbname=password%3Dhunter2+dbname%3Dflowforge",
        "postgres@host/password%3Dhunter2%20dbname%3Dflowforge",
        "postgres@host/postgresql%3A%2F%2Fpostgres%3Ahunter2%40host%2Fdb",
        "postgres@host/x?dbname=postgres%3A%2F%2Fpostgres%3Ahunter2%40host%2Fdb",
        "host/db?host=password%3Dhunter2",
        "host/db?hostaddr=password%3Dhunter2",
        "host/db?port=5432%20password%3Dhunter2",
        "host/db?host=one&host=two%20hunter2",
        "host/db%0Ahunter2%3D",
        "password%3Dhunter2/db",
        "[::1%25hunter2]/db",
    ],
)
def test_no_form_of_the_url_shows_its_password(rest: str) -> None:
    for driver in ("postgresql", "postgresql+psycopg"):
        name = shown(f"{driver}://{rest}")
        assert name and SECRET not in name


def test_the_name_still_says_where_the_data_is() -> None:
    for written, name in (
        ("ann:pw@host:5433/db", "host:5433/db"),
        ("ann:p:w@db-1.example/flow_forge", "db-1.example/flow_forge"),
        ("ann:pw@[::1]:5433/db", "[::1]:5433/db"),
        ("/db?host=%2Frun%2Fpg&user=ann&password=pw&connect_timeout=3", "/run/pg/db"),
        ("/db?host=/run/pg", "/run/pg/db"),
        ("one:5432/x?host=two&dbname=y&port=5433", "two:5433/y"),
        ("/db", "/db"),
    ):
        assert shown(f"postgresql://{written}") == f"postgresql://{name}"


def test_a_store_that_gets_a_url_as_it_is_refuses_one_that_is_not_plain() -> None:
    for more in ({"dbname": "password=hunter2 dbname=db"}, {"host": "a=hunter2"}):
        with pytest.raises(ValueError) as refused:
            Store(make_url("postgresql+psycopg://host/db").update_query_dict(more))
        assert SECRET not in str(refused.value)


def test_a_password_with_an_at_sign_has_to_be_escaped() -> None:
    assert "write @ as %40" in shown("postgresql://ann:p@w@host/db")
    url = postgres_url("postgresql://ann:p%40w@host/db", "FLOWFORGE_DATABASE_URL")
    assert (url.password, url.host) == ("p@w", "host")
