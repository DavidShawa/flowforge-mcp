import logging
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client
from office import execute

from flowforge import usecases
from flowforge.__main__ import find_principal
from flowforge.calls import App
from flowforge.core.directory import Principal, UserId
from flowforge.examples import load_example
from flowforge.policy import POLICY, READ_ONLY
from flowforge.server import build_server
from flowforge.store import AuditEntry, Store, Tx, list_audit

pytestmark = pytest.mark.anyio

ADMIN_TOOLS = {
    "create_process",
    "update_process_draft",
    "validate_process",
    "publish_process",
    "create_draft_from_published",
    "backtest_draft",
}
OPEN_TOOLS = {
    "get_process",
    "get_definition_schema",
    "start_process_instance",
    "list_pending_approvals",
    "approve_request",
    "reject_request",
    "resubmit_request",
    "get_instance",
    "search_requests",
    "transfer_task",
    "remind_approvers",
    "get_audit_log",
    "get_comment_context",
    "simulate_request",
}
ARGUMENTS: dict[str, dict[str, Any]] = {
    "get_definition_schema": {},
    "create_process": {"definition": load_example("purchase_approval")},
    "update_process_draft": {
        "process_key": "purchase_approval",
        "definition": load_example("purchase_approval"),
    },
    "validate_process": {"process_key": "purchase_approval"},
    "publish_process": {"process_key": "purchase_approval"},
    "create_draft_from_published": {"process_key": "purchase_approval"},
    "get_process": {"process_key": "purchase_approval"},
    "start_process_instance": {"process_key": "purchase_approval", "form": {}},
    "list_pending_approvals": {},
    "approve_request": {"task_id": "REQ-0001-T2"},
    "reject_request": {"task_id": "REQ-0001-T2", "comment": "Too expensive"},
    "resubmit_request": {"instance_id": "REQ-0001", "form": {}},
    "get_instance": {"instance_id": "REQ-0001"},
    "search_requests": {"process_key": "purchase_approval"},
    "transfer_task": {"task_id": "REQ-0001-T2", "to_user_id": "evan"},
    "remind_approvers": {"instance_id": "REQ-0001"},
    "get_audit_log": {"instance_id": "REQ-0001"},
    "get_comment_context": {"task_id": "REQ-0001-T2"},
    "simulate_request": {"process_key": "purchase_approval", "form": {}},
    "backtest_draft": {"process_key": "purchase_approval"},
}
OPTIONAL = {
    "start_process_instance": {"idempotency_key"},
    "approve_request": {"comment"},
    "list_pending_approvals": {"applicant", "process_key", "after", "limit"},
    "search_requests": {"status", "involvement", "text", "after", "limit"},
    "transfer_task": {"comment"},
    "get_audit_log": {"actor", "tool", "outcome", "limit"},
    "simulate_request": {"version"},
    "backtest_draft": {"limit"},
}
TARGETS = {
    "process_key": "process",
    "definition": "process",
    "instance_id": "instance",
    "task_id": "task",
}


async def call(store: Store, user: str, tool: str, **arguments: Any) -> dict[str, Any]:
    async with Client(build_server(App(store, find_principal(store, UserId(user))))) as client:
        envelope = (await client.call_tool(tool, arguments)).structured_content
    assert envelope is not None and set(envelope) == {"ok", "data", "error"}
    assert envelope["ok"] is (envelope["error"] is None) is (envelope["data"] is not None)
    return envelope


def audit(store: Store) -> list[AuditEntry]:
    with store.read() as tx:
        return list_audit(tx)


async def test_every_tool_is_listed_with_what_an_agent_needs(store: Store) -> None:
    async with Client(build_server(App(store, find_principal(store, UserId("dana"))))) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    assert set(tools) == ADMIN_TOOLS | OPEN_TOOLS
    views = {
        "get_definition_schema": "DefinitionSchemaView",
        "create_process": "DraftView",
        "update_process_draft": "DraftView",
        "validate_process": "ValidationReport",
        "publish_process": "PublishView",
        "create_draft_from_published": "DraftView",
        "get_process": "ProcessView",
        "start_process_instance": "StartedView",
        "list_pending_approvals": "PendingApprovals",
        "approve_request": "ApprovalView",
        "reject_request": "RejectionView",
        "resubmit_request": "InstanceView",
        "get_instance": "InstanceView",
        "search_requests": "FoundRequests",
        "transfer_task": "TaskTransferView",
        "remind_approvers": "ReminderSentView",
        "get_audit_log": "AuditRows",
        "get_comment_context": "CommentContextView",
        "simulate_request": "SimulationView",
        "backtest_draft": "BacktestReport",
    }
    for name, tool in tools.items():
        assert tool.output_schema is not None
        assert set(tool.output_schema["properties"]) == {"ok", "data", "error"}
        assert {"$ref": f"#/$defs/{views[name]}"} in tool.output_schema["properties"]["data"][
            "anyOf"
        ]
        confirmable = name in ("publish_process", "approve_request", "reject_request")
        optional = OPTIONAL.get(name, set())
        assert set(tool.input_schema["properties"]) == set(ARGUMENTS[name]) | optional | (
            {"confirmation_token"} if confirmable else set()
        )
        if confirmable:
            token = tool.input_schema["properties"]["confirmation_token"]
            assert "CONFIRMATION_REQUIRED" in token["description"]
        assert tool.description and "Next:" in tool.description

    for name in ("create_process", "update_process_draft"):
        assert "get_definition_schema" in (tools[name].description or "")

    hints = {name: tool.annotations for name, tool in tools.items() if tool.annotations}
    assert {name for name, hint in hints.items() if hint.read_only_hint} == {
        "get_definition_schema",
        "validate_process",
        "get_process",
        "list_pending_approvals",
        "get_instance",
        "search_requests",
        "get_audit_log",
        "get_comment_context",
        "simulate_request",
        "backtest_draft",
    }
    assert {name for name, hint in hints.items() if hint.read_only_hint} == READ_ONLY
    assert {name for name, hint in hints.items() if hint.destructive_hint} == {
        "update_process_draft",
        "publish_process",
        "approve_request",
        "reject_request",
        "resubmit_request",
        "transfer_task",
    }
    # Only these bring a request to a step that notifies, which an outside system can hear of.
    assert {name for name, hint in hints.items() if hint.open_world_hint} == {
        "start_process_instance",
        "approve_request",
        "resubmit_request",
    }


async def test_every_registered_tool_has_a_policy_row(store: Store) -> None:
    server = build_server(App(store, find_principal(store, UserId("dana"))))
    assert {tool.name for tool in await server.list_tools()} == set(POLICY)


@pytest.mark.parametrize("tool", sorted(ADMIN_TOOLS | OPEN_TOOLS))
@pytest.mark.parametrize(
    ("role", "user"),
    [
        ("admin", "alice"),
        ("employee", "dana"),
        ("manager", "marcus"),
        ("finance", "frank"),
        ("it", "ines"),
    ],
)
async def test_policy(store: Store, role: str, user: str, tool: str) -> None:
    envelope = await call(store, user, tool, **ARGUMENTS[tool])

    allowed = role == "admin" or tool in OPEN_TOOLS
    code = envelope["error"] and envelope["error"]["code"]
    assert (code != "PERMISSION_DENIED") is allowed

    [entry] = audit(store)
    assert (entry.actor_id, entry.tool) == (user, tool)
    assert (entry.outcome == "denied") is not allowed
    if not envelope["ok"] and ARGUMENTS[tool]:
        assert entry.target_type == TARGETS[next(iter(ARGUMENTS[tool]))]
        assert entry.target_id in ("purchase_approval", "REQ-0001", "REQ-0001-T2")


async def test_an_employee_cannot_create_a_process_and_the_attempt_is_audited(
    store: Store,
) -> None:
    refused = await call(store, "dana", "create_process", **ARGUMENTS["create_process"])

    assert refused["error"]["code"] == "PERMISSION_DENIED"
    [entry] = audit(store)
    assert (entry.actor_id, entry.tool, entry.outcome, entry.error_code) == (
        "dana",
        "create_process",
        "denied",
        "PERMISSION_DENIED",
    )
    assert (entry.target_type, entry.target_id) == ("process", "purchase_approval")
    missing = await call(store, "alice", "get_process", process_key="purchase_approval")
    assert missing["error"]["code"] == "NOT_FOUND"


async def test_a_successful_change_and_a_failed_one_each_leave_one_row(store: Store) -> None:
    created = await call(store, "alice", "create_process", **ARGUMENTS["create_process"])
    assert created["data"]["validation"] == {"valid": True, "issues": []}
    again = await call(store, "alice", "create_process", **ARGUMENTS["create_process"])
    assert again["error"]["code"] == "INVALID_STATE"

    first, second = audit(store)
    assert (first.outcome, first.error_code, first.target_id) == ("ok", None, "purchase_approval")
    assert first.detail is not None and first.detail["version_no"] == 1
    assert (second.outcome, second.error_code) == ("failed", "INVALID_STATE")


async def test_a_malformed_definition_comes_back_in_the_envelope(store: Store) -> None:
    refused = await call(store, "alice", "create_process", definition={"key": ["not", "text"]})
    assert refused["error"]["code"] == "INVALID_INPUT"
    assert refused["error"]["details"]["issues"]
    [entry] = audit(store)
    assert (entry.outcome, entry.target_type, entry.target_id) == ("failed", None, None)


async def test_the_change_is_rolled_back_when_its_audit_row_cannot_be_written(
    store: Store, path: Path
) -> None:
    execute(
        path,
        "CREATE TRIGGER no_ok_rows BEFORE INSERT ON audit_log WHEN NEW.outcome = 'ok' "
        "BEGIN SELECT RAISE(ABORT, 'disk trouble'); END",
    )
    failed = await call(store, "alice", "create_process", **ARGUMENTS["create_process"])
    assert failed["error"]["code"] == "INTERNAL_ERROR"
    missing = await call(store, "alice", "validate_process", process_key="purchase_approval")
    assert missing["error"]["code"] == "NOT_FOUND"


async def test_an_unexpected_exception_is_logged_and_audited_but_not_shown(
    store: Store, path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    execute(path, "ALTER TABLE processes RENAME TO misplaced")
    with caplog.at_level(logging.ERROR):
        failed = await call(store, "dana", "get_process", process_key="purchase_approval")

    assert failed["error"] == {
        "code": "INTERNAL_ERROR",
        "message": "The server failed unexpectedly and changed nothing. Its log has the details.",
        "details": None,
    }
    assert "no such table" in caplog.text and "Traceback" in caplog.text
    [entry] = audit(store)
    assert (entry.outcome, entry.error_code) == ("failed", "INTERNAL_ERROR")
    assert (entry.target_type, entry.target_id) == ("process", "purchase_approval")


BUSY = {
    "code": "BUSY",
    "message": "Another process is using the database, so nothing was changed. "
    "Try the same call again shortly.",
    "details": None,
}


@pytest.mark.parametrize("tool", ["create_process", "publish_process", "get_process"])
async def test_a_busy_database_is_reported_in_the_envelope(
    store: Store, path: Path, caplog: pytest.LogCaptureFixture, tool: str
) -> None:
    await call(store, "alice", "create_process", **ARGUMENTS["create_process"])
    impatient = Store(path, busy_timeout=0.05)
    with caplog.at_level(logging.ERROR), store.write():
        busy = await call(impatient, "alice", tool, **ARGUMENTS[tool])

    assert busy["error"] == BUSY
    # The lock was still taken when the audit row was due, so the log has it instead.
    [record] = caplog.records
    assert record.exc_info is None  # one line, without a traceback
    for part in ("alice", tool, "purchase_approval", "BUSY"):
        assert part in record.getMessage()
    assert len(audit(store)) == 1


@pytest.mark.parametrize(
    ("user", "tool", "arguments", "refusal"),
    [
        ("alice", "get_process", {"process_key": "purchase"}, "NOT_FOUND"),
        ("dana", "validate_process", {"process_key": "purchase"}, "PERMISSION_DENIED"),
        ("dana", "list_pending_approvals", {"limit": 51}, "INVALID_INPUT"),
        ("dana", "publish_process", {"process_key": "purchase"}, "PERMISSION_DENIED"),
    ],
)
async def test_a_refusal_is_not_given_while_its_audit_row_has_to_wait(
    store: Store,
    path: Path,
    caplog: pytest.LogCaptureFixture,
    user: str,
    tool: str,
    arguments: dict[str, Any],
    refusal: str,
) -> None:
    await call(store, "alice", "create_process", **ARGUMENTS["create_process"])
    before = len(audit(store))
    impatient = Store(path, busy_timeout=0.05)
    with caplog.at_level(logging.ERROR), store.write():
        busy = await call(impatient, user, tool, **arguments)
    assert busy["error"] == BUSY
    [record] = caplog.records
    assert refusal in record.getMessage()
    assert len(audit(store)) == before

    again = await call(impatient, user, tool, **arguments)
    assert again["error"]["code"] == refusal
    assert audit(store)[-1].error_code == refusal


async def test_a_refused_look_up_whose_audit_row_cannot_be_written_says_nothing(
    store: Store, path: Path
) -> None:
    execute(path, "ALTER TABLE audit_log RENAME TO misplaced")
    failed = await call(store, "dana", "get_process", process_key="purchase")
    assert failed["error"]["code"] == "INTERNAL_ERROR"


@pytest.mark.parametrize("tool", ["get_definition_schema", "create_process"])
async def test_a_long_look_up_makes_nobody_wait(
    store: Store, path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    impatient = Store(path, busy_timeout=0.05)
    look_up = usecases.list_pending_approvals
    meanwhile = []

    def long_look_up(tx: Tx, principal: Principal, **arguments: Any) -> Any:
        answer = look_up(tx, principal, **arguments)
        meanwhile.append(anyio.run(partial(call, impatient, "alice", tool, **ARGUMENTS[tool])))
        return answer

    monkeypatch.setattr(usecases, "list_pending_approvals", long_look_up)
    assert (await call(store, "dana", "list_pending_approvals"))["ok"]

    [other] = meanwhile
    assert other["ok"], other["error"]
    assert [entry.tool for entry in audit(store)] == [tool, "list_pending_approvals"]


async def test_a_look_up_without_its_audit_row_gives_no_data(store: Store, path: Path) -> None:
    await call(store, "alice", "create_process", **ARGUMENTS["create_process"])
    execute(
        path,
        "CREATE TRIGGER no_ok_rows BEFORE INSERT ON audit_log WHEN NEW.outcome = 'ok' "
        "BEGIN SELECT RAISE(ABORT, 'disk trouble'); END",
    )
    failed = await call(store, "alice", "get_process", process_key="purchase_approval")
    assert failed["error"]["code"] == "INTERNAL_ERROR"
    assert (audit(store)[-1].tool, audit(store)[-1].outcome) == ("get_process", "failed")


async def test_a_refused_look_up_leaves_its_audit_row(store: Store) -> None:
    refused = await call(store, "dana", "get_instance", instance_id="REQ-0001")

    assert refused["error"]["code"] == "NOT_FOUND"
    [entry] = audit(store)
    assert (entry.actor_id, entry.tool, entry.outcome, entry.error_code) == (
        "dana",
        "get_instance",
        "failed",
        "NOT_FOUND",
    )
    assert (entry.target_type, entry.target_id) == ("instance", "REQ-0001")


@pytest.mark.parametrize("tool", ["create_process", "get_definition_schema"])
async def test_a_busy_call_is_audited_when_the_lock_is_free_again(
    store: Store, path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    impatient = Store(path, busy_timeout=0.05)
    attempts = impatient.write

    @contextmanager
    def busy_once() -> Iterator[Tx]:
        monkeypatch.undo()
        with store.write(), attempts() as tx:
            yield tx

    monkeypatch.setattr(impatient, "write", busy_once)
    busy = await call(impatient, "alice", tool, **ARGUMENTS[tool])

    assert busy["error"] == BUSY
    [entry] = audit(store)
    assert (entry.outcome, entry.error_code) == ("failed", "BUSY")


async def test_a_failed_call_keeps_its_answer_when_the_audit_row_cannot_be_written(
    store: Store, path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    execute(path, "ALTER TABLE audit_log RENAME TO misplaced")
    with caplog.at_level(logging.ERROR):
        refused = await call(store, "dana", "create_process", **ARGUMENTS["create_process"])

    assert refused["error"]["code"] == "PERMISSION_DENIED"
    [record] = caplog.records
    assert record.exc_info is None  # one line, without a traceback
    for part in ("dana", "create_process", "process", "purchase_approval", "PERMISSION_DENIED"):
        assert part in record.getMessage()
