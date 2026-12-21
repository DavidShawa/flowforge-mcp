import os
import subprocess
import sys
from pathlib import Path

import pytest

from flowforge.core.definition import ProcessDefinition
from flowforge.core.errors import DomainError
from flowforge.examples import load_example
from flowforge.store import Store, insert_process, load_process


def flowforge(cwd: Path, *command: str, **env: str) -> subprocess.CompletedProcess[str]:
    inherited = {key: value for key, value in os.environ.items() if key[:10] != "FLOWFORGE_"}
    return subprocess.run(
        [sys.executable, "-m", "flowforge", *command],
        cwd=cwd,
        env=inherited | env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    ("env", "complaint"),
    [
        ({}, "FLOWFORGE_USER"),
        ({"FLOWFORGE_USER": ""}, "FLOWFORGE_USER"),
        ({"FLOWFORGE_USER": "mallory"}, "mallory"),
    ],
)
def test_serve_refuses_to_start(tmp_path: Path, env: dict[str, str], complaint: str) -> None:
    result = flowforge(tmp_path, "serve", **env)
    assert result.returncode != 0
    assert complaint in result.stderr and "Traceback" not in result.stderr
    assert result.stdout == ""


def test_serve_starts_and_creates_the_default_file(tmp_path: Path) -> None:
    result = flowforge(tmp_path, "serve", FLOWFORGE_USER="alice")  # stdin is empty, so it ends
    assert (result.returncode, result.stdout) == (0, "")
    assert (tmp_path / "flowforge.db").exists()


def test_reset_empties_the_file_named_by_the_environment(tmp_path: Path) -> None:
    path = tmp_path / "demo.db"
    store = Store(path)
    store.initialize()
    with store.write() as tx:
        insert_process(tx, ProcessDefinition.model_validate(load_example("purchase_approval")))

    result = flowforge(tmp_path, "reset", FLOWFORGE_DB=str(path))

    assert result.returncode == 0, result.stderr
    with store.read() as tx, pytest.raises(DomainError):
        load_process(tx, "purchase_approval")
    assert not (tmp_path / "flowforge.db").exists()
