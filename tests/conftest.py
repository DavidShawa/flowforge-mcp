"""What more than one test file starts from."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from databases import (
    Location,
    NewDatabase,
    drop,
    postgres_schemas,
    pytest_addoption,
    pytest_collection_modifyitems,
    pytest_configure,
    sqlite_file,
)
from definitions import purchase
from office import Office

from flowforge.store import Store

__all__ = ["pytest_addoption", "pytest_collection_modifyitems", "pytest_configure"]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="session")
def new_database(pytestconfig: pytest.Config) -> Iterator[NewDatabase]:
    """Every test with a database gets it from here, so that it can run on both."""
    if pytestconfig.getoption("--postgres"):
        with postgres_schemas() as new:
            yield new
    else:
        yield sqlite_file


@pytest.fixture
def own_path(new_database: NewDatabase, tmp_path: Path) -> Iterator[Location]:
    """For the files whose tests share one database under `path`."""
    location = new_database(tmp_path)
    yield location
    drop(location)


@pytest.fixture
def path(own_path: Location) -> Location:
    return own_path


@pytest.fixture
def store(path: Location) -> Store:
    store = Store(path)
    store.initialize()
    return store


@pytest.fixture
def empty_office(path: Location) -> Office:
    return Office(path)


@pytest.fixture
def office(empty_office: Office) -> Office:
    empty_office.publish(purchase())
    return empty_office


@pytest.fixture
def countersigned(empty_office: Office) -> Office:
    """REQ-0001 by dana waits for both fiona and frank."""
    empty_office.publish(purchase(countersigned=True))
    empty_office.buy()
    empty_office.approve("maya")
    return empty_office
