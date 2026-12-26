import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest
from databases import Location, environment, execute, held
from mcp import Client, StdioServerParameters, types
from mcp.client.stdio import stdio_client

from flowforge.core.definition import ProcessDefinition
from flowforge.core.errors import DomainError
from flowforge.examples import load_example
from flowforge.store import Store, insert_process, list_audit, load_process


def flowforge(
    cwd: Path, *command: str, typed: str = "", **env: str
) -> subprocess.CompletedProcess[str]:
    inherited = {key: value for key, value in os.environ.items() if key[:10] != "FLOWFORGE_"}
    return subprocess.run(
        [sys.executable, "-m", "flowforge", *command],
        cwd=cwd,
        env=inherited | env,
        input=typed,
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
        ({"FLOWFORGE_USER": "alice", "FLOWFORGE_CONFIRM": "never"}, "FLOWFORGE_CONFIRM"),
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


def test_reset_empties_the_database_named_by_the_environment(
    store: Store, path: Location, tmp_path: Path
) -> None:
    with store.write() as tx:
        insert_process(tx, ProcessDefinition.model_validate(load_example("purchase_approval")))

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result = flowforge(elsewhere, "reset", **environment(path))

    assert result.returncode == 0, result.stderr
    with store.read() as tx, pytest.raises(DomainError):
        load_process(tx, "purchase_approval")
    assert list(elsewhere.iterdir()) == []


# --- Real server processes over stdio ---


def server(path: Location, user: str, **env: str) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "flowforge", "serve"],
        env={"FLOWFORGE_USER": user} | environment(path) | env,
    )


async def call(client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
    envelope = (await client.call_tool(tool, arguments)).structured_content
    assert envelope is not None
    return envelope


async def data(client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
    envelope = await call(client, tool, **arguments)
    assert envelope["ok"], envelope["error"]
    return dict(envelope["data"])


@pytest.mark.anyio
async def test_five_servers_share_one_new_database_and_run_a_purchase(path: Location) -> None:
    clients: dict[str, Client] = {}
    everyone_is_ready, finished = anyio.Event(), anyio.Event()
    questions: list[str] = []

    async def say_yes(_context: Any, params: types.ElicitRequestParams) -> types.ElicitResult:
        questions.append(params.message)
        return types.ElicitResult(action="accept", content={})

    async def connect(user: str, **options: Any) -> None:
        async with Client(server(path, user), **options) as client:
            clients[user] = client
            if len(clients) == 5:
                everyone_is_ready.set()
            await finished.wait()

    with anyio.fail_after(30):
        async with anyio.create_task_group() as group:
            group.start_soon(lambda: connect("alice", elicitation_callback=say_yes))
            group.start_soon(lambda: connect("maya", elicitation_callback=say_yes, mode="legacy"))
            for user in ("dana", "fiona", "ines"):
                group.start_soon(connect, user)
            await everyone_is_ready.wait()

            definition = load_example("purchase_approval")
            await data(clients["alice"], "create_process", definition=definition)
            await data(clients["alice"], "publish_process", process_key="purchase_approval")

            form = {"item": "Oscilloscope", "amount": 8000}
            started = await data(
                clients["dana"],
                "start_process_instance",
                process_key="purchase_approval",
                form=form,
            )
            [item] = (await data(clients["maya"], "list_pending_approvals"))["items"]
            assert item["instance_id"] == started["instance_id"]
            await data(clients["maya"], "approve_request", task_id=item["task_id"])

            [item] = (await data(clients["fiona"], "list_pending_approvals"))["items"]
            assert item["node_name"] == "Finance review"
            arguments = {"task_id": item["task_id"]}
            required = await call(clients["fiona"], "approve_request", **arguments)
            token = required["error"]["details"]["confirmation_token"]
            await data(clients["fiona"], "approve_request", **arguments, confirmation_token=token)

            done = await data(clients["dana"], "get_instance", instance_id=started["instance_id"])
            assert done["status"] == "completed"
            assert [task["acted_by"] for task in done["tasks"]] == ["maya", "fiona"]

            hidden = await call(clients["ines"], "get_instance", instance_id=started["instance_id"])
            assert hidden["error"]["code"] == "NOT_FOUND"
            finished.set()

    assert len(questions) == 2
    with Store(path).read() as tx:
        rows = [(entry.actor_id, entry.tool, entry.outcome) for entry in list_audit(tx)]
    assert rows == [
        ("alice", "create_process", "ok"),
        ("alice", "publish_process", "ok"),
        ("dana", "start_process_instance", "ok"),
        ("maya", "list_pending_approvals", "ok"),
        ("maya", "approve_request", "ok"),
        ("fiona", "list_pending_approvals", "ok"),
        ("fiona", "approve_request", "confirmation_required"),
        ("fiona", "approve_request", "ok"),
        ("dana", "get_instance", "ok"),
        ("ines", "get_instance", "failed"),
    ]


@pytest.mark.anyio
async def test_a_crash_is_logged_to_stderr_and_the_server_goes_on(
    path: Location, tmp_path: Path
) -> None:
    log = tmp_path / "stderr.txt"
    with log.open("w") as stderr:
        transport = stdio_client(server(path, "alice", FLOWFORGE_CONFIRM="token"), errlog=stderr)
        with anyio.fail_after(30):
            async with Client(transport) as client:
                execute(path, "ALTER TABLE processes RENAME TO misplaced")
                failed = await call(client, "get_process", process_key="purchase_approval")
                await data(client, "list_pending_approvals")

    assert failed["error"]["code"] == "INTERNAL_ERROR"
    assert "processes" not in failed["error"]["message"]
    assert "Traceback" in log.read_text() and "sqlalchemy.exc" in log.read_text()


@pytest.mark.anyio
async def test_the_operator_can_force_tokens(path: Location) -> None:
    async def never(*_: Any) -> Any:
        raise AssertionError("nobody should be asked")

    parameters = server(path, "alice", FLOWFORGE_CONFIRM="token")
    with anyio.fail_after(30):
        async with Client(parameters, elicitation_callback=never) as client:
            await data(client, "create_process", definition=load_example("purchase_approval"))
            answer = await call(client, "publish_process", process_key="purchase_approval")
    assert answer["error"]["code"] == "CONFIRMATION_REQUIRED"


def test_a_command_that_finds_the_database_locked_says_so(path: Location, tmp_path: Path) -> None:
    Store(path).initialize()
    with held(path):
        result = flowforge(tmp_path, "reset", **environment(path))
    assert result.returncode == 1 and "is busy, so try again" in result.stderr
    assert "Traceback" not in result.stderr
