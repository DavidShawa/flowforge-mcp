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
    ],
)
def test_no_form_of_the_url_shows_its_password(rest: str) -> None:
    for driver in ("postgresql", "postgresql+psycopg"):
        name = shown(f"{driver}://{rest}")
        assert name and SECRET not in name


def test_the_name_still_says_where_the_data_is() -> None:
    assert shown("postgresql://ann:pw@host:5433/db") == "postgresql+psycopg://ann:***@host:5433/db"
    name = shown("postgresql:///db?host=%2Frun%2Fpg&user=ann&password=pw&connect_timeout=3")
    assert make_url(name).query == {"host": "/run/pg", "user": "ann"}


def test_a_password_with_an_at_sign_has_to_be_escaped() -> None:
    assert "write @ as %40" in shown("postgresql://ann:p@w@host/db")
    url = postgres_url("postgresql://ann:p%40w@host/db", "FLOWFORGE_DATABASE_URL")
    assert (url.password, url.host) == ("p@w", "host")
