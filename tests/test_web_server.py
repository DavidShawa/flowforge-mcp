"""One real HTTP server for everyone: MCP, REST and the page on one port."""

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from databases import Location, NewDatabase, environment
from definitions import PURCHASE
from mcp import Client, types
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from office import agree
from test_cli import call, data, flowforge, server

from flowforge.examples import load_example
from flowforge.store import Store, list_audit

ROOT = Path(__file__).parent.parent
# Off by default, so the line in the example is a comment.
[TOKENS] = re.findall(r"^# FLOWFORGE_TOKENS=(.*)$", (ROOT / ".env.example").read_text(), re.M)
FORM = {"item": "Oscilloscope", "amount": 8000}


@contextmanager
def serving(
    path: Location, *options: str, tokens: str = TOKENS
) -> Iterator[tuple[str, subprocess.Popen[str]]]:
    process = subprocess.Popen(
        [sys.executable, "-m", "flowforge", "serve-http", *options, "--port", "0"],
        env=os.environ | environment(path) | {"FLOWFORGE_TOKENS": tokens},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        [_, mcp, _] = [process.stdout.readline() for _ in range(3)]
        # With --public-url, the address of this process comes last.
        yield mcp.split()[-1].removesuffix("/mcp"), process
    finally:
        process.kill()
        process.wait()


@pytest.fixture
def url(path: Location) -> Iterator[str]:
    with serving(path) as (url, _):
        yield url


@pytest.fixture(scope="module")
def empty_url(tmp_path_factory: pytest.TempPathFactory, new_database: NewDatabase) -> Iterator[str]:
    """The command of the container on a free port, for all the tests that write nothing."""
    [command] = re.findall(r"^CMD (.*)$", (ROOT / "Dockerfile").read_text(), re.M)
    [program, name, *options, flag, port] = json.loads(command)
    assert (program, name, flag, port) == ("flowforge", "serve-http", "--port", "8322")
    path = new_database(tmp_path_factory.mktemp("empty"))
    with serving(path, *options) as (url, _):
        yield url


@asynccontextmanager
async def connect(url: str, user: str, **options: Any) -> AsyncIterator[Client]:
    token = dict(entry.split("=") for entry in TOKENS.split(","))[user]
    async with create_mcp_http_client(headers={"Authorization": f"Bearer {token}"}) as http:
        async with Client(streamable_http_client(f"{url}/mcp", http_client=http), **options) as c:
            yield c


def fetch(url: str, **options: Any) -> tuple[int, Any]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, **options), timeout=10) as answer:
            return answer.status, json.load(answer)
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


async def publish(admin: Client) -> None:
    await data(admin, "create_process", definition=load_example(PURCHASE))
    required = await call(admin, "publish_process", process_key=PURCHASE)
    token = required["error"]["details"]["confirmation_token"]
    await data(admin, "publish_process", process_key=PURCHASE, confirmation_token=token)


# --- MCP ---


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_each_token_acts_as_its_own_user_in_one_server(
    url: str, path: Location, mode: Any
) -> None:
    async with (
        connect(url, "alice", mode=mode) as alice,
        connect(url, "dana", mode=mode) as dana,
        connect(url, "maya", mode=mode) as maya,
    ):
        assert len((await dana.list_tools()).tools) == 20
        refused = await call(dana, "create_process", definition=load_example(PURCHASE))
        assert refused["error"]["code"] == "PERMISSION_DENIED"
        await publish(alice)

        started = await data(dana, "start_process_instance", process_key=PURCHASE, form=FORM)
        assert started["applicant_id"] == "dana"
        assert (await data(dana, "list_pending_approvals"))["items"] == []
        [item] = (await data(maya, "list_pending_approvals"))["items"]

        task = {"task_id": item["task_id"]}
        assert (await call(dana, "approve_request", **task))["error"]["code"] == "NOT_ASSIGNEE"
        required = (await call(maya, "approve_request", **task))["error"]
        assert required["code"] == "CONFIRMATION_REQUIRED"
        once = {"confirmation_token": required["details"]["confirmation_token"]}
        stolen = await call(alice, "approve_request", **task, **once)
        assert not stolen["ok"]
        await data(maya, "approve_request", **task, **once)
        again = await call(maya, "approve_request", **task, **once)
        assert not again["ok"]

    with Store(path).read() as tx:
        rows = [(e.actor_id, e.tool, e.outcome) for e in list_audit(tx)]
    assert rows == [
        ("dana", "create_process", "denied"),
        ("alice", "create_process", "ok"),
        ("alice", "publish_process", "confirmation_required"),
        ("alice", "publish_process", "ok"),
        ("dana", "start_process_instance", "ok"),
        ("dana", "list_pending_approvals", "ok"),
        ("maya", "list_pending_approvals", "ok"),
        ("dana", "approve_request", "denied"),
        ("maya", "approve_request", "confirmation_required"),
        ("alice", "approve_request", "denied"),
        ("maya", "approve_request", "ok"),
        ("maya", "approve_request", "failed"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_the_user_is_asked_through_the_client(url: str, mode: Any) -> None:
    asked: list[str] = []

    async def say_yes(context: Any, params: types.ElicitRequestParams) -> types.ElicitResult:
        asked.append(params.message)
        return await agree(context, params)

    async with connect(url, "alice", mode=mode, elicitation_callback=say_yes) as alice:
        await data(alice, "create_process", definition=load_example(PURCHASE))
        await data(alice, "publish_process", process_key=PURCHASE)
    [question] = asked
    assert "Publish version 1" in question


@pytest.mark.anyio
async def test_a_call_leaves_the_same_audit_row_as_over_stdio(
    url: str, path: Location, new_database: NewDatabase, tmp_path: Location
) -> None:
    other = new_database(tmp_path / "stdio")
    async with connect(url, "alice") as over_http, Client(server(other, "alice")) as over_stdio:
        for client in (over_http, over_stdio):
            await publish(client)
            await call(client, "approve_request", task_id="REQ-0001-T1")

    def rows(database: Path) -> list[dict[str, Any]]:
        with Store(database).read() as tx:
            return [asdict(entry) | {"at": None} for entry in list_audit(tx)]

    assert len(rows(path)) == 4
    assert rows(path) == rows(other)


INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}


def post(url: str, message: Any, **headers: str) -> tuple[int, Any]:
    """The status of an MCP message sent by hand, and the id of the session it opened."""
    accept = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    request = urllib.request.Request(
        f"{url}/mcp",
        data=json.dumps(message).encode(),
        headers=accept | {name.replace("_", "-"): value for name, value in headers.items()},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            return answer.status, answer.headers["Mcp-Session-Id"]
    except urllib.error.HTTPError as error:
        return error.code, error.headers["WWW-Authenticate"]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer fake-demo-token-dan"},
        {"Authorization": "Basic fake-demo-token-dana"},
        {"Authorization": "fake-demo-token-dana"},
    ],
)
def test_a_missing_or_wrong_token_gets_401(empty_url: str, headers: dict[str, str]) -> None:
    status, challenge = post(empty_url, INITIALIZE, **headers)
    assert status == 401 and challenge.startswith("Bearer")
    assert post(empty_url, INITIALIZE, Authorization="Bearer fake-demo-token-dana")[0] == 200


def test_a_session_cannot_be_used_with_the_token_of_someone_else(empty_url: str) -> None:
    dana = {"Authorization": "Bearer fake-demo-token-dana"}
    _, session = post(empty_url, INITIALIZE, **dana)
    ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
    assert post(empty_url, ping, **dana, Mcp_Session_Id=session)[0] == 200
    maya = {"Authorization": "Bearer fake-demo-token-maya"}
    assert post(empty_url, ping, **maya, Mcp_Session_Id=session)[0] == 404


def test_a_foreign_website_cannot_reach_it(empty_url: str) -> None:
    dana = {"Authorization": "Bearer fake-demo-token-dana"}
    assert post(empty_url, INITIALIZE, **dana, Origin="http://example.com")[0] == 403
    assert post(empty_url, INITIALIZE, **dana, Host="example.com")[0] == 421
    assert fetch(f"{empty_url}/api/requests", headers={"Host": "example.com"})[0] == 400


# --- REST and the page ---


@pytest.mark.anyio
async def test_rest_returns_what_the_store_holds(url: str) -> None:
    assert fetch(f"{url}/health") == (200, {"status": "ok"})
    assert fetch(f"{url}/api/processes") == (200, [])
    assert fetch(f"{url}/api/requests") == (200, {"requests": [], "older_requests": 0})
    assert fetch(f"{url}/api/audit") == (200, {"rows": [], "total": 0})

    async with connect(url, "alice") as alice, connect(url, "dana") as dana:
        await publish(alice)
        for amount in (8000, 100):
            form = FORM | {"amount": amount}
            await data(dana, "start_process_instance", process_key=PURCHASE, form=form)

    _, [process] = fetch(f"{url}/api/processes")
    assert (process["key"], process["current_version"]) == (PURCHASE, 1)
    assert [version["status"] for version in process["versions"]] == ["published"]

    _, listed = fetch(f"{url}/api/requests")
    assert [request["id"] for request in listed["requests"]] == ["REQ-0002", "REQ-0001"]
    _, request = fetch(f"{url}/api/requests/REQ-0001")
    assert request == listed["requests"][1]
    assert (request["applicant_id"], request["form"], request["status"]) == (
        "dana",
        FORM,
        "running",
    )
    assert [(task["status"], task["candidates"]) for task in request["tasks"]] == [
        ("pending", ["maya"])
    ]
    assert [(step["node_id"], step["status"], step["held_by"]) for step in request["steps"]] == [
        ("manager_approval", "pending", ["maya"]),
        ("submitted", "passed", []),
        ("amount_check", "not_reached", []),
        ("finance_review", "not_reached", []),
        ("notify_office", "not_reached", []),
        ("done", "not_reached", []),
    ]
    assert request["taken"] == ["to_manager"]
    assert fetch(f"{url}/api/requests/REQ-0009")[0] == 404

    _, audit = fetch(f"{url}/api/audit?limit=2")
    assert audit["total"] == 5
    assert [(row["actor_id"], row["tool"], row["target_id"]) for row in audit["rows"]] == [
        ("dana", "start_process_instance", "REQ-0002"),
        ("dana", "start_process_instance", "REQ-0001"),
    ]
    assert len(fetch(f"{url}/api/audit")[1]["rows"]) == 5
    for limit in ("0", "-1", "100000", "all"):
        assert fetch(f"{url}/api/audit?limit={limit}")[0] == 422


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_rest_refuses_writes(empty_url: str, method: str) -> None:
    addresses = (
        "health",
        "api/processes",
        "api/requests",
        "api/requests/REQ-0001",
        "api/requests/REQ-0001/steps",
        "api/processes/purchase_approval/versions/1/paths",
        "api/audit",
        "api/pipeline",
        "api/telemetry",
        "api/telemetry/runs",
    )
    for address in addresses:
        assert fetch(f"{empty_url}/{address}", method=method, data=b"{}")[0] == 405


PAGE = (
    "",
    "index.html",
    "app.js",
    "events",
    "api/processes",
    "api/requests",
    "api/audit",
    "api/pipeline",
    "api/telemetry",
)
OPEN_TO_ALL = ("--host", "0.0.0.0")
DANA = {"Authorization": "Bearer fake-demo-token-dana"}


@pytest.fixture(scope="module")
def bare_url(tmp_path_factory: pytest.TempPathFactory, new_database: NewDatabase) -> Iterator[str]:
    """Listens on every address and was not told to serve the page."""
    path = new_database(tmp_path_factory.mktemp("bare"))
    with serving(path, *OPEN_TO_ALL, "--allow-host", "flow.test", "--allow-host", "10.1.2.3") as (
        url,
        _,
    ):
        yield url


@pytest.mark.parametrize(
    "address",
    [
        *PAGE,
        "api/requests/REQ-0001",
        "api/requests/REQ-0001/steps",
        "api/processes/purchase_approval/versions/1/paths",
    ],
)
@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "flow.test"])
def test_a_port_that_others_reach_has_no_page_unless_the_operator_asks(
    bare_url: str, address: str, host: str
) -> None:
    assert fetch(f"{bare_url}/{address}", headers={"Host": host})[0] == 404


def test_a_port_without_the_page_still_serves_mcp_and_health(bare_url: str) -> None:
    assert fetch(f"{bare_url}/health") == (200, {"status": "ok"})
    assert post(bare_url, INITIALIZE)[0] == 401
    assert post(bare_url, INITIALIZE, **DANA)[0] == 200


@pytest.mark.parametrize("host", ["flow.test", "flow.test:8322", "Flow.Test", "10.1.2.3:8322"])
def test_a_client_may_use_the_names_that_the_operator_allows(bare_url: str, host: str) -> None:
    assert post(bare_url, INITIALIZE, **DANA, Host=host)[0] == 200
    assert post(bare_url, INITIALIZE, **DANA, Host=host, Origin="http://flow.test")[0] == 200
    assert fetch(f"{bare_url}/health", headers={"Host": host})[0] == 200


@pytest.mark.parametrize("host", ["example.com", "sub.flow.test", "10.1.2.4", "flow.test.evil"])
def test_any_other_name_is_refused(bare_url: str, host: str) -> None:
    assert post(bare_url, INITIALIZE, **DANA, Host=host)[0] == 421
    assert fetch(f"{bare_url}/health", headers={"Host": host})[0] == 400


def test_the_operator_can_serve_the_page_to_everyone_who_reaches_the_port(path: Location) -> None:
    with serving(path, *OPEN_TO_ALL, "--with-page", "--allow-host", "flow.test") as (url, _):
        for host in ("127.0.0.1", "flow.test"):
            for address in ("health", "api/processes"):
                assert fetch(f"{url}/{address}", headers={"Host": host})[0] == 200


def test_the_output_says_where_the_page_is_or_how_to_turn_it_on(path: Location) -> None:
    def third_line(*options: str) -> str:
        process = subprocess.Popen(
            [sys.executable, "-m", "flowforge", "serve-http", *options, "--port", "0"],
            env=os.environ | environment(path) | {"FLOWFORGE_TOKENS": TOKENS},
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert process.stdout is not None
            return [process.stdout.readline() for _ in range(3)][-1]
        finally:
            process.kill()
            process.wait()

    assert third_line().startswith("Open http://127.0.0.1:")
    assert third_line("--host", "localhost").startswith("Open http://localhost:")
    assert third_line(*OPEN_TO_ALL, "--with-page").startswith("Open http://127.0.0.1:")
    assert "--with-page" in third_line(*OPEN_TO_ALL)


def test_the_page_and_its_stream_are_on_the_same_port(empty_url: str) -> None:
    with urllib.request.urlopen(empty_url, timeout=10) as answer:
        assert b"Flowforge" in answer.read()
    with urllib.request.urlopen(f"{empty_url}/events", timeout=10) as stream:
        while not (line := stream.readline()).startswith(b"data: "):
            pass
    assert json.loads(line.removeprefix(b"data: "))["requests"] == []


def test_the_health_check_of_the_container_passes_and_fails(empty_url: str) -> None:
    compose = (ROOT / "docker-compose.yml").read_text()
    [test] = re.findall(r"^ +test: (\[.*\])$", compose, re.M)
    [kind, program, option, code] = json.loads(test)
    assert (kind, program, option) == ("CMD", "python", "-c")
    assert "http://127.0.0.1:8322/health" in code

    def check(address: str) -> int:
        probe = code.replace("http://127.0.0.1:8322", address)
        return subprocess.run([sys.executable, "-c", probe], capture_output=True).returncode

    assert check(empty_url) == 0
    assert check("http://127.0.0.1:1") != 0


# --- Starting and stopping ---


@pytest.mark.parametrize(
    ("tokens", "complaint"),
    [
        ("alice=secret-1,mallory=secret-2", "entry 2 of FLOWFORGE_TOKENS is for an unknown user"),
        ("secret-1=alice", "unknown user"),
        ("alice=", "entry 1"),
        ("secret-1", "entry 1"),
        ("alice=secret-1,", "entry 2"),
        ("alice=secret 1", "entry 1"),
        ("alice=secret-1,dana=secret-1", "entry 2 of FLOWFORGE_TOKENS repeats"),
    ],
)
def test_it_refuses_to_start_with_bad_tokens(
    tmp_path: Location, tokens: str, complaint: str
) -> None:
    result = flowforge(tmp_path, "serve-http", "--port", "0", FLOWFORGE_TOKENS=tokens)
    assert result.returncode != 0
    assert complaint in result.stderr and "Traceback" not in result.stderr
    assert "secret" not in result.stdout + result.stderr


@pytest.mark.anyio
async def test_it_stops_while_a_client_is_listening(path: Location) -> None:
    with serving(path) as (url, process):
        with suppress(Exception):  # the client loses its server
            async with connect(url, "dana") as dana, dana.listen(tools_list_changed=True):
                process.terminate()
                process.wait(timeout=8)
        assert process.poll() is not None


@pytest.mark.parametrize(
    ("options", "complaint"),
    [
        (("--host", "::1"), "IPv6 is not supported"),
        (("--host", "[::]"), "IPv6 is not supported"),
        (("--allow-host", "::1"), "IPv6 is not supported"),
        (("--allow-host", "*"), "not a host name"),
        (("--allow-host", "*.flow.test"), "not a host name"),
        (("--allow-host", "http://flow.test"), "a host name without a port"),
        (("--allow-host", "flow.test:8322"), "without a port"),
        (("--allow-host", ""), "not a host name"),
    ],
)
def test_an_address_that_would_not_work_is_refused(
    tmp_path: Location, options: tuple[str, str], complaint: str
) -> None:
    result = flowforge(tmp_path, "serve-http", *options, FLOWFORGE_TOKENS=TOKENS)
    assert result.returncode != 0
    assert complaint in " ".join(result.stderr.split())
    assert "Traceback" not in result.stderr
