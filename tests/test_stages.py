"""How each call went, stage by stage, as it is stored beside its audit row."""

import json
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from databases import Location, connected, dump, dump_file, execute, held, refuse_ok_rows
from definitions import PURCHASE, purchase
from mcp import Client, MCPError, types
from office import Office, agree, over_http, signed_in
from opentelemetry import trace
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from flowforge import stages, usecases
from flowforge.__main__ import find_principal
from flowforge.calls import App
from flowforge.core.directory import UserId
from flowforge.core.text import MAX_NAME
from flowforge.identity import FixedTokens
from flowforge.server import build_server
from flowforge.store import Store, StoreBusy, Tx

pytestmark = pytest.mark.anyio

MODES = pytest.mark.parametrize("mode", ["auto", "legacy"])
TRANSPORTS = pytest.mark.parametrize("transport", ["stdio", "http"])
TASK = {"task_id": "REQ-0001-T2"}
TOKENS = {f"token-of-{user}": UserId(user) for user in ("alice", "dana", "maya")}


@dataclass(frozen=True)
class Row:
    tool: str
    outcome: str
    error_code: str | None
    stages: list[dict[str, Any]]
    protocol_version: str | None
    transport: str
    client_name: str | None
    result_bytes: int

    @property
    def concluded(self) -> list[tuple[str, str]]:
        return [(stage["name"], stage["conclusion"]) for stage in self.stages]

    def fingerprint(self, name: str) -> str:
        [found] = [stage["fingerprint"] for stage in self.stages if stage["name"] == name]
        return str(found)


def _decoded(stages: Any) -> Any:
    return json.loads(stages) if isinstance(stages, str) else stages  # as the driver gives it


def rows(path: Location) -> list[Row]:
    """Oldest first, and never an audit row without its stats or the other way round."""
    with connected(path) as conn:
        ids = [
            conn.execute(f"SELECT {column} FROM {table} ORDER BY 1").fetchall()
            for column, table in (("id", "audit_log"), ("audit_id", "audit_log_stats"))
        ]
        assert ids[0] == ids[1]
        found = conn.execute(
            "SELECT tool, outcome, error_code, stages, protocol_version, transport, client_name, "
            "result_bytes FROM audit_log JOIN audit_log_stats ON audit_id = id ORDER BY id"
        ).fetchall()
    return [Row(*row[:3], _decoded(row[3]), *row[4:]) for row in found]


@contextmanager
def one_more(path: Path) -> Iterator[list[Row]]:
    """The rows of the calls inside, whose stages took no longer than the calls themselves."""
    before = len(rows(path))
    new: list[Row] = []
    began = time.perf_counter()
    yield new
    wall = (time.perf_counter() - began) * 1000
    new += rows(path)[before:]
    spent = [stage["ms"] for row in new for stage in row.stages]
    assert all(ms >= 0 for ms in spent)
    assert sum(spent) <= wall


@asynccontextmanager
async def client_of(
    store: Store, user: str, transport: str = "stdio", mode: Any = "auto", **options: Any
) -> AsyncIterator[Client]:
    """`stdio` runs in this process, for one user as `flowforge serve` does."""
    if transport == "stdio":
        app = App(store, find_principal(store, UserId(user)))
        async with Client(build_server(app), mode=mode, **options) as client:
            yield client
    else:
        with over_http(build_server(App(store, FixedTokens(TOKENS)))) as url:
            async with signed_in(url, f"token-of-{user}", mode=mode, **options) as client:
                yield client


def text_of(result: types.CallToolResult) -> str:
    [content] = result.content
    assert isinstance(content, types.TextContent)
    return content.text


@pytest.fixture
def waiting(path: Path) -> Store:
    """REQ-0001 by dana waits for maya. Not an Office, whose calls would be in the way."""
    store = Store(path)
    store.initialize()
    with store.write() as tx:
        alice, dana = (find_principal(store, UserId(user)) for user in ("alice", "dana"))
        usecases.create_process(tx, alice, purchase())
        usecases.publish_process(tx, alice, PURCHASE)
        form = {"item": "Oscilloscope", "amount": 8000}
        usecases.start_process_instance(tx, dana, PURCHASE, form)
    return store


@TRANSPORTS
@MODES
async def test_a_look_up_and_a_refusal(
    waiting: Store, path: Path, transport: str, mode: str
) -> None:
    who = "process" if transport == "stdio" else "token"
    info = types.Implementation(name="Brightwater desk", version="1")
    async with client_of(waiting, "maya", transport, mode, client_info=info) as maya:
        with one_more(path) as seen:
            shown = await maya.call_tool("get_instance", {"instance_id": "REQ-0001"})
        [row] = seen
        assert row.concluded == [
            ("identity", who),
            ("policy", "allowed"),
            ("execution", "read"),
            ("audit", "written"),
        ]
        assert (row.transport, row.client_name) == (transport, "Brightwater desk")
        assert row.protocol_version == maya.protocol_version
        assert row.result_bytes == len(text_of(shown).encode())

        with one_more(path) as seen:
            refused = await maya.call_tool("publish_process", {"process_key": PURCHASE})
        [row] = seen
        assert row.concluded == [("identity", who), ("policy", "denied"), ("audit", "written")]
        assert row.result_bytes == len(text_of(refused).encode())

        with one_more(path) as seen:
            await maya.call_tool("get_instance", {"instance_id": "REQ-0777"})
        [row] = seen
        assert row.concluded[2:] == [("execution", "refused"), ("audit", "written")]


async def test_a_change_that_needs_no_confirmation(waiting: Store, path: Path) -> None:
    async with client_of(waiting, "dana") as dana:
        with one_more(path) as seen:
            await dana.call_tool("remind_approvers", {"instance_id": "REQ-0001"})
    [row] = seen
    assert row.outcome == "ok"
    assert row.concluded[2:] == [("execution", "write"), ("audit", "written")]


@TRANSPORTS
@MODES
async def test_a_change_that_is_confirmed_by_token(
    waiting: Store, path: Path, transport: str, mode: str
) -> None:
    async with client_of(waiting, "maya", transport, mode) as maya:
        with one_more(path) as seen:
            asked = await maya.call_tool("approve_request", TASK)
        [first] = seen
        assert first.concluded[1:] == [
            ("policy", "allowed"),
            ("rehearsal", "ok"),
            ("confirmation", "token_issued"),
            ("audit", "written"),
        ]
        assert first.result_bytes == len(text_of(asked).encode())

        with one_more(path) as seen:
            guess = {"confirmation_token": "cf_guess"}
            await maya.call_tool("approve_request", TASK | guess)
        [wrong] = seen
        assert wrong.error_code == "CONFIRMATION_INVALID"
        assert wrong.concluded[2:] == [
            ("rehearsal", "ok"),
            ("confirmation", "token_wrong"),
            ("audit", "written"),
        ]

        assert asked.structured_content is not None
        token = asked.structured_content["error"]["details"]["confirmation_token"]
        with one_more(path) as seen:
            await maya.call_tool("approve_request", TASK | {"confirmation_token": token})
        [second] = seen
        assert second.outcome == "ok"
        assert second.concluded[1:] == [
            ("policy", "allowed"),
            ("rehearsal", "ok"),
            ("confirmation", "token_accepted"),
            ("execution", "write_matched"),
            ("audit", "written"),
        ]
        fingerprint = second.fingerprint("execution")
        assert len(fingerprint) == 12
        assert {row.fingerprint("rehearsal") for row in (first, wrong, second)} == {fingerprint}


@TRANSPORTS
@MODES
async def test_a_change_that_is_confirmed_through_the_client(
    waiting: Store, path: Path, transport: str, mode: str
) -> None:
    async def say_no(_context: Any, _params: types.ElicitRequestParams) -> types.ElicitResult:
        return types.ElicitResult(action="decline")

    async with client_of(waiting, "maya", transport, mode, elicitation_callback=say_no) as maya:
        with one_more(path) as seen:
            await maya.call_tool("approve_request", TASK)
    [row] = seen
    assert row.outcome == "declined"
    assert row.concluded[2:] == [
        ("rehearsal", "ok"),
        ("confirmation", "client_declined"),
        ("audit", "written"),
    ]

    async with client_of(waiting, "maya", transport, mode, elicitation_callback=agree) as maya:
        with one_more(path) as seen:
            await maya.call_tool("approve_request", TASK)
    [row] = seen
    assert row.outcome == "ok"
    assert row.concluded[1:] == [
        ("policy", "allowed"),
        ("rehearsal", "ok"),
        ("confirmation", "client_agreed"),
        ("execution", "write_matched"),
        ("audit", "written"),
    ]
    assert row.fingerprint("rehearsal") == row.fingerprint("execution")


async def test_a_change_that_would_differ_by_now(waiting: Store, path: Path) -> None:
    async def meanwhile(_context: Any, _params: types.ElicitRequestParams) -> types.ElicitResult:
        """The form is part of what the user agrees to."""
        execute(path, 'UPDATE instances SET form = \'{"item": "Desk", "amount": 8000}\'')
        return types.ElicitResult(action="accept", content={})

    # With the older protocol, the rehearsal is not repeated after the answer.
    async with client_of(waiting, "maya", mode="legacy", elicitation_callback=meanwhile) as maya:
        with one_more(path) as seen:
            await maya.call_tool("approve_request", TASK)
    [row] = seen
    assert row.error_code == "CONFIRMATION_INVALID"
    assert row.concluded[3:] == [
        ("confirmation", "client_agreed"),
        ("execution", "write_mismatched"),
        ("audit", "written"),
    ]
    assert row.fingerprint("rehearsal") != row.fingerprint("execution")


@TRANSPORTS
@MODES
async def test_resources_and_prompts(waiting: Store, path: Path, transport: str, mode: str) -> None:
    done = [("policy", "allowed"), ("execution", "read"), ("audit", "written")]
    async with client_of(waiting, "maya", transport, mode) as maya:
        for uri in ("flowforge://processes", "flowforge://requests/REQ-0001"):
            with one_more(path) as seen:
                [content] = (await maya.read_resource(uri)).contents
            [row] = seen
            assert row.concluded[1:] == done
            assert isinstance(content, types.TextResourceContents)
            assert row.result_bytes == len(content.text.encode())
            assert (row.transport, row.protocol_version) == (transport, maya.protocol_version)
            assert row.client_name == "mcp"

        with one_more(path) as seen:
            with pytest.raises(MCPError) as caught:
                await maya.read_resource("flowforge://requests/REQ-0777")
        [row] = seen
        assert row.concluded[2:] == [("execution", "refused"), ("audit", "written")]
        assert row.result_bytes == len(caught.value.error.message.encode())

        # It shows two resources, and each has a row and stages of its own.
        with one_more(path) as seen:
            await maya.get_prompt("explain_request", {"instance_id": "REQ-0001"})
        assert [row.concluded[1:] for row in seen] == [done, done]
        assert {row.protocol_version for row in seen} == {maya.protocol_version}


class BusyOnce(Store):
    """Another process holds the file when this one wants to `write` first. A `read` never waits for
    that, and is only busy when the server has no connection left."""

    def __init__(self, path: Location, first: str) -> None:
        super().__init__(path, busy_timeout=0.05)
        self._path, self.first = path, first
        self.waited_ms = 0.0

    @contextmanager
    def _attempt(self, kind: str) -> Iterator[Tx]:
        begin = getattr(super(), kind)
        if self.first == kind == "read":
            self.first = ""
            began = time.perf_counter()
            time.sleep(0.05)
            self.waited_ms = 1000 * (time.perf_counter() - began)
            raise StoreBusy
        if self.first == kind:
            self.first = ""
            with held(self._path):
                began = time.perf_counter()
                try:
                    with begin() as tx:
                        yield tx
                finally:
                    self.waited_ms = 1000 * (time.perf_counter() - began)
        else:
            with begin() as tx:
                yield tx

    def write(self) -> Any:
        return self._attempt("write")

    def read(self) -> Any:
        return self._attempt("read")


@pytest.mark.parametrize(
    ("user", "tool", "arguments", "first", "expected"),
    [
        ("dana", "remind_approvers", {"instance_id": "REQ-0001"}, "write", [("execution", "busy")]),
        # Only the row of a look-up has to wait.
        ("dana", "get_instance", {"instance_id": "REQ-0001"}, "write", [("execution", "read")]),
        ("maya", "approve_request", TASK, "read", [("rehearsal", "busy")]),
        ("maya", "approve_request", TASK, "write", [("rehearsal", "ok"), ("confirmation", "busy")]),
    ],
)
async def test_a_busy_database(
    waiting: Store,
    path: Path,
    user: str,
    tool: str,
    arguments: dict[str, Any],
    first: str,
    expected: list[tuple[str, str]],
) -> None:
    store = BusyOnce(path, "")
    async with client_of(store, user) as client:
        store.first = first
        with one_more(path) as seen:
            await client.call_tool(tool, arguments)
    [row] = seen
    assert row.error_code == "BUSY"
    assert row.concluded == [
        ("identity", "process"),
        ("policy", "allowed"),
        *expected,
        ("audit", "written"),
    ]
    # The whole wait counts for the stage that needed the lock. The others may be slow too.
    waited = "audit" if tool == "get_instance" else expected[-1][0]
    [spent] = [stage["ms"] for stage in row.stages if stage["name"] == waited]
    assert spent >= store.waited_ms - 0.001 >= 45  # stored with three digits


async def test_a_change_that_was_rolled_back_did_not_write(waiting: Store, path: Path) -> None:
    refuse_ok_rows(path)
    async with client_of(waiting, "dana") as dana:
        with one_more(path) as seen:
            await dana.call_tool("remind_approvers", {"instance_id": "REQ-0001"})
    [row] = seen
    assert row.error_code == "INTERNAL_ERROR"
    assert row.concluded[2:] == [("execution", "failed"), ("audit", "written")]


async def test_without_its_stats_a_call_changes_nothing(waiting: Store, path: Path) -> None:
    execute(path, "ALTER TABLE audit_log_stats RENAME TO misplaced")
    before = dump(path)
    async with client_of(waiting, "dana") as dana:
        failed = await dana.call_tool("remind_approvers", {"instance_id": "REQ-0001"})
    assert failed.structured_content is not None
    assert failed.structured_content["error"]["code"] == "INTERNAL_ERROR"
    assert dump(path) == before


async def test_nothing_that_was_said_in_a_call_is_stored_here(waiting: Store, path: Path) -> None:
    secret = "hunter2-XYZZY"
    info = types.Implementation(name="n" * 5000, version=secret, title=secret)

    async def try_everything(client: Client) -> list[str]:
        form = {"item": secret, "amount": 10}
        start = {"process_key": PURCHASE, "form": form, "idempotency_key": secret}
        await client.call_tool("start_process_instance", start)
        await client.call_tool("start_process_instance", start | {"form": {secret: secret}})
        await client.call_tool("search_requests", {"text": secret})
        await client.call_tool("get_instance", {"instance_id": secret})
        await client.call_tool("approve_request", TASK | {"confirmation_token": secret})
        with pytest.raises(MCPError):
            await client.read_resource(f"flowforge://requests/{secret}")
        with pytest.raises(MCPError):
            await client.get_prompt("explain_request", {"instance_id": secret})
        reject = TASK | {"comment": secret}
        asked = (await client.call_tool("reject_request", reject)).structured_content
        assert asked is not None
        token = asked["error"]["details"]["confirmation_token"]
        await client.call_tool("reject_request", reject | {"confirmation_token": token})
        return [token]

    async with client_of(waiting, "maya", "http", client_info=info) as maya:
        tokens = await try_everything(maya)

    assert len(rows(path)) == 9
    assert rows(path)[-1].outcome == "ok"
    assert {row.client_name for row in rows(path)} == {"n" * MAX_NAME}
    stored = [line for line in dump(path) if line.startswith("audit_log_stats:")]
    assert len(stored) == 9
    said = [secret, *tokens, *TOKENS, "Oscilloscope", "REQ-", PURCHASE]
    assert [word for word in said if any(word in line for line in stored)] == []
    assert any(secret in line for line in dump(path)), "the calls did store it elsewhere"


@pytest.mark.sqlite(reason="no older version wrote to PostgreSQL")
def test_a_file_from_before_the_stages_gets_their_table_and_keeps_working(
    office: Office, path: Path
) -> None:
    office.buy()
    complete = {line for line in dump_file(path) if line.startswith("CREATE")}
    execute(path, "DROP TABLE audit_log_stats")
    before = [line for line in dump_file(path) if "audit_log" in line]

    upgraded = Office(path)
    assert {line for line in dump_file(path) if line.startswith("CREATE")} == complete
    assert set(before) <= set(dump_file(path))

    upgraded.approve("maya")
    log = upgraded.ok("alice", "get_audit_log")["rows"]
    assert [row["tool"] for row in log][:2] == ["approve_request", "list_pending_approvals"]
    assert len(log) == 5  # three from before the upgrade
    with closing(sqlite3.connect(path)) as conn:
        with_stats = conn.execute("SELECT audit_id FROM audit_log_stats").fetchall()
    assert with_stats == [(4,), (5,), (6,)]


async def test_each_stage_is_a_span_under_that_of_the_message(
    waiting: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only with what the API has, because no exporter is installed here."""
    made: list[tuple[str, int, Any, int]] = []

    class Tracer(trace.NoOpTracer):
        def start_span(self, name: str, *_: Any, **options: Any) -> Any:  # type: ignore[override]
            parent = trace.get_current_span().get_span_context().span_id
            made.append((name, parent, options["attributes"], options["start_time"]))
            return trace.INVALID_SPAN

    monkeypatch.setattr(stages, "_tracer", Tracer())
    of_the_message = SpanContext(1, 2, is_remote=False, trace_flags=TraceFlags(1))
    began = time.time_ns()
    async with client_of(waiting, "dana") as dana:
        with trace.use_span(NonRecordingSpan(of_the_message)):
            await dana.call_tool("get_instance", {"instance_id": "REQ-0001"})
    assert [(name, options["flowforge.conclusion"]) for name, _, options, _ in made] == [
        ("flowforge identity", "process"),
        ("flowforge policy", "allowed"),
        ("flowforge execution", "read"),
        ("flowforge audit", "written"),
    ]
    starts = [start for *_, start in made]
    assert began <= starts[0] and starts == sorted(starts)
    assert {parent for _, parent, *_ in made} == {of_the_message.span_id}
