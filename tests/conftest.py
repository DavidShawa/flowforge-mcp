"""What more than one test file starts from."""

from pathlib import Path

import pytest
from definitions import purchase
from office import Office

from flowforge.store import Store


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "flowforge.db"


@pytest.fixture
def store(path: Path) -> Store:
    store = Store(path)
    store.initialize()
    return store


@pytest.fixture
def empty_office(path: Path) -> Office:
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
