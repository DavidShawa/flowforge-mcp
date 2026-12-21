import json
import logging
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, types

from flowforge import usecases
from flowforge.__main__ import find_principal
from flowforge.calls import App
from flowforge.core.directory import UserId
from flowforge.examples import load_example
from flowforge.server import build_server
from flowforge.store import AuditEntry, Store, list_audit

pytestmark = pytest.mark.anyio

MODES = pytest.mark.parametrize("mode", ["auto", "legacy"])
NOON = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
YES = types.ElicitResult(action="accept", content={})
NO = types.ElicitResult(action="decline")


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


class Person:
    """Answers questions in order, and can do something else while a question is open."""

    def __init__(
        self, *answers: types.ElicitResult, meanwhile: Callable[[], Any] = lambda: None
    ) -> None:
        self.answers = list(answers)
        self.questions: list[str] = []
        self.meanwhile = meanwhile

    async def __call__(self, _context: Any, params: types.ElicitRequestParams) -> Any:
        self.questions.append(params.message)
        if len(self.questions) == 1:
            self.meanwhile()
        return self.answers.pop(0)


async def call(
    store: Store,
    user: str,
    tool: str,
    arguments: dict[str, Any],
    person: Person | None = None,
    at: datetime = NOON,
    always_use_tokens: bool = False,
    **client: Any,
) -> dict[str, Any]:
    principal = find_principal(store, UserId(user))
    server = build_server(App(store, principal, lambda: at, always_use_tokens))
    async with Client(server, elicitation_callback=person, **client) as connection:
        envelope = (await connection.call_tool(tool, arguments)).structured_content
    assert envelope is not None
    return envelope


def do(store: Store, user: str, usecase: Callable[..., Any], *args: Any) -> Any:
    """Change the state directly, without a tool call."""
    principal = find_principal(store, UserId(user))
    with store.write() as tx:
        return usecase(tx, principal, *args).data


def publish(store: Store, key: str = "purchase_approval") -> None:
    do(store, "alice", usecases.create_process, load_example(key))
    do(store, "alice", usecases.publish_process, key)


def request(store: Store, item: str = "Oscilloscope", amount: int = 8000) -> str:
    """Returns the task of the applicant's manager, maya."""
    form = {"item": item, "amount": amount}
    view = do(store, "dana", usecases.start_process_instance, "purchase_approval", form)
    return str(view.tasks[0].task_id)


def status(store: Store, task_id: str) -> str:
    view = do(store, "alice", usecases.get_instance, task_id.rpartition("-")[0])
    return next(str(task.status) for task in view.tasks if task.task_id == task_id)


def published_version(store: Store, key: str = "purchase_approval") -> int | None:
    current = do(store, "alice", usecases.get_process, key).current
    return current.version_no if current else None


def audit(store: Store) -> list[AuditEntry]:
    with store.read() as tx:
        return list_audit(tx)


def outcomes(store: Store) -> list[tuple[str, str | None]]:
    return [(entry.outcome, entry.error_code) for entry in audit(store)]


def execute(path: Path, *statements: str) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        for statement in statements:
            conn.execute(statement)


def dump(path: Path) -> str:
    with closing(sqlite3.connect(path)) as conn:
        return "\n".join(conn.iterdump())


def code(envelope: dict[str, Any]) -> str | None:
    return envelope["error"]["code"] if envelope["error"] else None


async def token_for(store: Store, user: str, tool: str, arguments: dict[str, Any]) -> str:
    required = await call(store, user, tool, arguments)
    assert code(required) == "CONFIRMATION_REQUIRED"
    return str(required["error"]["details"]["confirmation_token"])


# --- The client asks the user ---


@MODES
async def test_accepting_approves_once(store: Store, mode: str) -> None:
    publish(store)
    task = request(store)
    person = Person(YES)

    envelope = await call(store, "maya", "approve_request", {"task_id": task}, person, mode=mode)

    assert envelope["ok"], envelope["error"]
    assert [node["node_id"] for node in envelope["data"]["instance"]["current_nodes"]] == [
        "finance_review"
    ]
    assert status(store, task) == "approved"
    assert len(do(store, "alice", usecases.get_instance, "REQ-0001").tasks) == 2
    assert len(person.questions) == 1
    [entry] = audit(store)
    assert (entry.actor_id, entry.tool, entry.outcome) == ("maya", "approve_request", "ok")
    assert (entry.target_type, entry.target_id) == ("instance", "REQ-0001")


@MODES
@pytest.mark.parametrize(
    "answer",
    [
        NO,
        types.ElicitResult(action="cancel"),
    ],
    ids=["decline", "cancel"],
)
async def test_anything_but_accept_changes_nothing(
    store: Store, mode: str, answer: types.ElicitResult
) -> None:
    publish(store)
    task = request(store)

    envelope = await call(
        store, "maya", "approve_request", {"task_id": task}, Person(answer), mode=mode
    )

    assert code(envelope) == "CONFIRMATION_DECLINED"
    assert status(store, task) == "pending"
    [entry] = audit(store)
    assert (entry.outcome, entry.error_code) == ("declined", "CONFIRMATION_DECLINED")
    assert (entry.target_type, entry.target_id) == ("task", task)


def relax_the_draft(store: Store) -> None:
    """Makes `item` optional, which no condition reads, so the draft stays valid."""
    definition = load_example("purchase_approval")
    definition["form_fields"][0]["required"] = False
    do(store, "alice", usecases.update_process_draft, "purchase_approval", definition)


async def test_a_change_while_the_user_thinks_voids_the_answer_in_legacy_mode(
    store: Store,
) -> None:
    do(store, "alice", usecases.create_process, load_example("purchase_approval"))
    person = Person(YES, meanwhile=lambda: relax_the_draft(store))
    arguments = {"process_key": "purchase_approval"}

    envelope = await call(store, "alice", "publish_process", arguments, person, mode="legacy")

    assert code(envelope) == "CONFIRMATION_INVALID"
    assert published_version(store) is None
    assert outcomes(store) == [("failed", "CONFIRMATION_INVALID")]


@pytest.mark.parametrize(("second_answer", "version"), [(NO, None), (YES, 1)])
async def test_a_change_while_the_user_thinks_asks_again_in_auto_mode(
    store: Store, second_answer: types.ElicitResult, version: int | None
) -> None:
    do(store, "alice", usecases.create_process, load_example("purchase_approval"))
    person = Person(YES, second_answer, meanwhile=lambda: relax_the_draft(store))
    arguments = {"process_key": "purchase_approval"}

    await call(store, "alice", "publish_process", arguments, person, mode="auto")

    first, second = person.questions
    assert 'field "item": string, required' in first
    assert 'field "item": string, optional' in second
    assert published_version(store) == version
    assert len(audit(store)) == 1


@MODES
async def test_a_colleague_who_approves_first_wins(store: Store, mode: str) -> None:
    publish(store)
    do(store, "maya", usecases.approve_request, request(store))
    [item] = do(store, "fiona", usecases.list_pending_approvals).items
    person = Person(
        YES, meanwhile=lambda: do(store, "frank", usecases.approve_request, item.task_id)
    )

    envelope = await call(
        store, "fiona", "approve_request", {"task_id": item.task_id}, person, mode=mode
    )

    assert code(envelope) == "INVALID_STATE"
    view = do(store, "alice", usecases.get_instance, "REQ-0001")
    assert view.tasks[-1].acted_by == "frank"
    assert outcomes(store) == [("failed", "INVALID_STATE")]


@MODES
@pytest.mark.parametrize(
    ("user", "tool", "refusal", "outcome"),
    [
        ("dana", "approve_request", "NOT_ASSIGNEE", "denied"),
        ("frank", "approve_request", "NOT_FOUND", "failed"),  # may not see the request yet
        ("frank", "publish_process", "PERMISSION_DENIED", "denied"),
        ("alice", "publish_process", "INVALID_STATE", "failed"),  # there is no draft
    ],
)
async def test_a_call_that_cannot_succeed_asks_nobody(
    store: Store, mode: str, user: str, tool: str, refusal: str, outcome: str
) -> None:
    publish(store)
    task = request(store)
    if refusal == "PERMISSION_DENIED":  # with a draft, only the role is in the way
        do(store, "alice", usecases.create_draft_from_published, "purchase_approval")
    approving = tool == "approve_request"
    arguments = {"task_id": task} if approving else {"process_key": "purchase_approval"}
    person = Person()

    envelope = await call(store, user, tool, arguments, person, mode=mode)

    assert code(envelope) == refusal
    assert person.questions == []
    assert outcomes(store) == [(outcome, refusal)]


@MODES
async def test_a_crash_before_the_question_stays_inside_the_envelope(
    store: Store, path: Path, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    execute(path, "ALTER TABLE tasks RENAME TO misplaced")
    with caplog.at_level(logging.ERROR):
        envelope = await call(
            store, "maya", "approve_request", {"task_id": "REQ-0001-T2"}, Person(), mode=mode
        )
    assert code(envelope) == "INTERNAL_ERROR"
    assert "no such table" not in json.dumps(envelope)
    assert "no such table" in caplog.text
    assert outcomes(store) == [("failed", "INTERNAL_ERROR")]


# --- Tokens ---


@MODES
async def test_without_a_token_the_summary_and_a_token_come_back(store: Store, mode: str) -> None:
    publish(store)
    task = request(store)

    envelope = await call(store, "maya", "approve_request", {"task_id": task}, mode=mode)

    assert code(envelope) == "CONFIRMATION_REQUIRED"
    details = envelope["error"]["details"]
    assert set(details) == {"summary", "confirmation_token", "expires_at", "next_step"}
    assert details["confirmation_token"].startswith("cf_")
    assert details["expires_at"] == "2026-12-21T12:10:00Z"
    assert "Oscilloscope" in details["summary"]
    assert status(store, task) == "pending"
    assert outcomes(store) == [("confirmation_required", "CONFIRMATION_REQUIRED")]


async def test_a_token_works_until_it_expires(store: Store) -> None:
    publish(store)
    task = request(store)
    arguments = {"task_id": task, "comment": "Fine by me"}
    arguments["confirmation_token"] = await token_for(store, "maya", "approve_request", arguments)

    expired = NOON + timedelta(minutes=10)
    envelope = await call(store, "maya", "approve_request", arguments, at=expired)
    assert code(envelope) == "CONFIRMATION_INVALID"
    assert "without confirmation_token" in envelope["error"]["message"]
    assert status(store, task) == "pending"

    in_time = expired - timedelta(seconds=1)
    envelope = await call(store, "maya", "approve_request", arguments, at=in_time)
    assert envelope["ok"], envelope["error"]
    assert envelope["data"]["comment"] == "Fine by me"
    assert status(store, task) == "approved"
    assert [outcome for outcome, _ in outcomes(store)] == ["confirmation_required", "failed", "ok"]


async def test_a_token_that_expires_while_the_write_waits_is_refused(
    store: Store, path: Path
) -> None:
    publish(store)
    task = request(store)
    arguments = {"task_id": task}
    arguments["confirmation_token"] = await token_for(store, "maya", "approve_request", arguments)
    locked_reads = 0

    def clock() -> datetime:
        """In time until the write has its lock. The first look at the time under a lock is the
        preview's, which holds one too."""
        nonlocal locked_reads
        with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as other:
            try:
                other.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                locked_reads += 1
        return NOON + timedelta(minutes=11 if locked_reads > 1 else 9)

    server = build_server(App(store, find_principal(store, UserId("maya")), clock))
    async with Client(server) as client:
        envelope = (await client.call_tool("approve_request", arguments)).structured_content

    assert envelope is not None and code(envelope) == "CONFIRMATION_INVALID"
    assert "without confirmation_token" in envelope["error"]["message"]
    assert locked_reads > 1
    assert status(store, task) == "pending"


async def test_a_token_works_once(store: Store, path: Path) -> None:
    do(store, "alice", usecases.create_process, load_example("purchase_approval"))
    arguments = {"process_key": "purchase_approval"}
    arguments["confirmation_token"] = await token_for(store, "alice", "publish_process", arguments)
    assert (await call(store, "alice", "publish_process", arguments))["ok"]

    # Restore the state from before, so that only the use of the token is different.
    execute(
        path,
        "UPDATE processes SET current_version_id = NULL",
        "UPDATE process_versions SET status = 'draft'",
    )
    envelope = await call(store, "alice", "publish_process", arguments)
    assert code(envelope) == "CONFIRMATION_INVALID"
    assert "without confirmation_token" in envelope["error"]["message"]
    assert published_version(store) is None


async def test_a_token_is_bound_to_the_user_and_the_arguments(store: Store) -> None:
    publish(store)
    mine, other = request(store), request(store)
    token = await token_for(store, "maya", "approve_request", {"task_id": mine})
    for arguments in ({"task_id": other}, {"task_id": mine, "comment": "Unlimited budget"}):
        envelope = await call(
            store, "maya", "approve_request", arguments | {"confirmation_token": token}
        )
        assert code(envelope) == "CONFIRMATION_INVALID"
    assert (status(store, mine), status(store, other)) == ("pending", "pending")

    do(store, "maya", usecases.approve_request, mine)
    [item] = do(store, "fiona", usecases.list_pending_approvals).items
    arguments = {"task_id": item.task_id}
    arguments["confirmation_token"] = await token_for(store, "fiona", "approve_request", arguments)
    envelope = await call(store, "frank", "approve_request", arguments)
    assert code(envelope) == "CONFIRMATION_INVALID"
    assert (await call(store, "fiona", "approve_request", arguments))["ok"]


async def test_a_token_of_one_admin_does_not_work_for_another(store: Store, path: Path) -> None:
    execute(path, """UPDATE users SET roles = '["admin"]' WHERE id = 'ivan'""")
    do(store, "alice", usecases.create_process, load_example("purchase_approval"))
    arguments = {"process_key": "purchase_approval"}
    arguments["confirmation_token"] = await token_for(store, "alice", "publish_process", arguments)

    assert code(await call(store, "ivan", "publish_process", arguments)) == "CONFIRMATION_INVALID"
    assert published_version(store) is None
    assert (await call(store, "alice", "publish_process", arguments))["ok"]


async def test_a_token_is_void_when_the_state_changed(store: Store) -> None:
    do(store, "alice", usecases.create_process, load_example("purchase_approval"))
    arguments = {"process_key": "purchase_approval"}
    arguments["confirmation_token"] = await token_for(store, "alice", "publish_process", arguments)
    relax_the_draft(store)

    envelope = await call(store, "alice", "publish_process", arguments)
    assert code(envelope) == "CONFIRMATION_INVALID"
    assert published_version(store) is None


async def test_a_token_survives_a_failed_attempt(store: Store, path: Path) -> None:
    publish(store)
    arguments = {"task_id": request(store)}
    arguments["confirmation_token"] = await token_for(store, "maya", "approve_request", arguments)

    execute(
        path,
        "CREATE TRIGGER no_ok_rows BEFORE INSERT ON audit_log WHEN NEW.outcome = 'ok' "
        "BEGIN SELECT RAISE(ABORT, 'disk trouble'); END",
    )
    assert code(await call(store, "maya", "approve_request", arguments)) == "INTERNAL_ERROR"
    assert status(store, arguments["task_id"]) == "pending"

    execute(path, "DROP TRIGGER no_ok_rows")
    assert (await call(store, "maya", "approve_request", arguments))["ok"]


@MODES
async def test_a_wrong_token_is_refused_even_when_the_client_could_ask(
    store: Store, mode: str
) -> None:
    publish(store)
    task = request(store)
    person = Person()
    arguments = {"task_id": task, "confirmation_token": "cf_guess"}

    envelope = await call(store, "maya", "approve_request", arguments, person, mode=mode)

    assert code(envelope) == "CONFIRMATION_INVALID"
    assert person.questions == []
    assert status(store, task) == "pending"
    assert outcomes(store) == [("failed", "CONFIRMATION_INVALID")]


@MODES
async def test_the_token_path_is_chosen_by_capability_or_by_the_operator(
    store: Store, mode: str
) -> None:
    publish(store)
    arguments = {"task_id": request(store)}
    person = Person()
    only_urls = types.ElicitationCapability(url=types.UrlElicitationCapability())
    for options in ({"elicitation_capabilities": only_urls}, {"always_use_tokens": True}):
        envelope = await call(
            store, "maya", "approve_request", arguments, person, mode=mode, **options
        )
        assert code(envelope) == "CONFIRMATION_REQUIRED"
    assert person.questions == []


async def test_a_raw_token_is_never_stored_or_logged(
    store: Store, path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    publish(store)
    arguments = {"task_id": request(store)}
    with caplog.at_level(logging.DEBUG):
        token = await token_for(store, "maya", "approve_request", arguments)
        arguments["confirmation_token"] = token
        late = NOON + timedelta(hours=1)
        await call(store, "maya", "approve_request", arguments, at=late)
        await call(store, "maya", "approve_request", arguments)
    assert len(audit(store)) == 3
    assert token not in dump(path)
    assert token not in caplog.text


# --- What the user reads ---


async def summary_of(store: Store, user: str, tool: str, arguments: dict[str, Any]) -> list[str]:
    required = await call(store, user, tool, arguments)
    return str(required["error"]["details"]["summary"]).splitlines()


async def test_an_approval_summary_has_what_the_approver_needs(store: Store) -> None:
    publish(store)
    arguments = {"task_id": request(store), "comment": "Needed for the lab"}

    assert await summary_of(store, "maya", "approve_request", arguments) == [
        'Approve "Department manager approval" for request REQ-0001?',
        "An approval cannot be undone.",
        'Process: "Purchase Approval", version 1',
        "Applicant: Dana Lee",
        'After this approval: waits for "Finance review" (Fiona Walsh or Frank Osei)',
        'Comment: "Needed for the lab"',
        'Form fields left empty: "justification"',
        "Form:",
        '  "item": "Oscilloscope"',
        '  "amount": 8000',
    ]


async def test_an_approval_summary_of_a_full_form_misses_nothing(store: Store) -> None:
    publish(store)
    form = {"item": "Desk", "amount": 100, "justification": ""}
    view = do(store, "dana", usecases.start_process_instance, "purchase_approval", form)
    arguments = {"task_id": view.tasks[0].task_id}
    lines = await summary_of(store, "maya", "approve_request", arguments)
    assert not any(line.startswith("Form fields left empty") for line in lines)
    assert lines[-1] == '  "justification": ""'


async def test_an_approval_summary_says_when_the_request_is_complete(store: Store) -> None:
    publish(store)
    lines = await summary_of(
        store, "maya", "approve_request", {"task_id": request(store, amount=3000)}
    )
    assert "After this approval: the request is complete" in lines
    assert "Notifies: Olivia Reed" in lines
    assert "Comment: none" in lines


async def test_a_publish_summary_describes_the_whole_process(store: Store) -> None:
    do(store, "alice", usecases.create_process, load_example("purchase_approval"))
    lines = await summary_of(
        store, "alice", "publish_process", {"process_key": "purchase_approval"}
    )
    draft = do(store, "alice", usecases.get_process, "purchase_approval").draft
    assert lines == [
        'Publish version 1 of "Purchase Approval" (purchase_approval)?',
        "A published version cannot be changed.",
        "This is the first published version.",
        "Form:",
        '  field "item": string, required',
        '  field "amount": number, required, at least 0.01',
        '  field "justification": string, optional',
        "Steps:",
        *(f"  {line}" for line in draft.outline),
    ]


async def test_a_publish_summary_says_what_changes_when_a_version_is_replaced(
    store: Store,
) -> None:
    publish(store)
    do(store, "alice", usecases.create_draft_from_published, "purchase_approval")
    arguments = {"process_key": "purchase_approval"}
    same = "The name, the form and the steps are the same as in version 1."
    assert same in await summary_of(store, "alice", "publish_process", arguments)

    relax_the_draft(store)
    lines = await summary_of(store, "alice", "publish_process", arguments)
    assert lines[:7] == [
        'Publish version 2 of "Purchase Approval" (purchase_approval)?',
        "A published version cannot be changed.",
        "It replaces version 1 for new requests. "
        "Requests that are already running keep their version.",
        "Changes from version 1:",
        '  - field "item": string, required',
        '  + field "item": string, optional',
        "Form:",
    ]


def variants() -> dict[str, dict[str, Any]]:
    """Valid definitions with the same key. Each has one property that `base` does not have."""
    big = {"field": "amount", "op": "gt", "value": 5000}
    small = {"field": "amount", "op": "gt", "value": 1000}

    def review(node_id: str, name: str, **rule: str) -> dict[str, Any]:
        assignee = rule or {"kind": "role", "role": "it"}
        return {"type": "userTask", "id": node_id, "name": name, "assignee": assignee}

    def flow(source: str, target: str, **more: Any) -> dict[str, Any]:
        return {"id": f"{source}_{target}", "source": source, "target": target} | more

    def define() -> dict[str, Any]:
        return {
            "key": "subject",
            "name": "Subject",
            "form_fields": [
                {"name": "item", "type": "string"},
                {"name": "amount", "type": "number"},
                {"name": "size", "type": "enum", "options": ["S", "L"]},
            ],
            "nodes": [
                {"type": "startEvent", "id": "start", "name": "Start"},
                {
                    "type": "exclusiveGateway",
                    "id": "check",
                    "name": "Check",
                    "default_flow": "check_c",
                },
                review("a", "A"),
                review("b", "B"),
                review("c", "C"),
                {
                    "type": "sendTask",
                    "id": "tell",
                    "name": "Tell",
                    "recipients": {"kind": "user", "user_id": "olivia"},
                },
                {"type": "endEvent", "id": "end", "name": "End"},
            ],
            "flows": [
                flow("start", "check"),
                flow("check", "a", condition=big),
                flow("check", "b", condition=small),
                flow("check", "c"),
                flow("a", "tell"),
                flow("b", "tell"),
                flow("c", "tell"),
                flow("tell", "end"),
            ],
        }

    made = {"base": define()}

    def vary(label: str) -> dict[str, Any]:
        made[label] = define()
        return made[label]

    vary("process name")["name"] = "Other"
    vary("field name")["form_fields"][0]["name"] = "thing"
    vary("field type")["form_fields"][0]["type"] = "date"
    vary("required")["form_fields"][0]["required"] = False
    vary("options")["form_fields"][2]["options"] = ["S", "XL"]
    vary("one odd option")["form_fields"][2]["options"] = ['S", "L']
    vary("minimum")["form_fields"][1]["min"] = 1
    vary("other minimum")["form_fields"][1]["min"] = 1.5
    vary("extra field")["form_fields"].append({"name": "more", "type": "boolean"})
    nodes = {
        "role": {"kind": "role", "role": "finance"},
        "user": {"kind": "user", "user_id": "ines"},
        "manager": {"kind": "applicant_manager"},
    }
    for label, rule in nodes.items():
        vary(f"approver {label}")["nodes"][2]["assignee"] = rule
    vary("everyone")["nodes"][2]["completion"] = "all"
    vary("recipient")["nodes"][5]["recipients"]["user_id"] = "marcus"
    vary("node type")["nodes"][2] = {
        "type": "sendTask",
        "id": "a",
        "name": "A",
        "recipients": {"kind": "role", "role": "it"},
    }
    for op in ("gte", "lt", "eq"):
        vary(f"operator {op}")["flows"][1]["condition"] = big | {"op": op}
    vary("value")["flows"][1]["condition"] = big | {"value": 5001}
    vary("condition field")["flows"][1]["condition"] = {"field": "size", "op": "eq", "value": "S"}
    vary("condition list")["flows"][1]["condition"] = {"field": "size", "op": "in", "value": ["S"]}
    vary("target")["flows"][4]["target"] = "end"

    flows = vary("order of the conditions")["flows"]
    flows[1], flows[2] = flows[2], flows[1]
    other_default = vary("default flow")
    other_default["nodes"][1]["default_flow"] = "check_a"
    del other_default["flows"][1]["condition"]
    other_default["flows"][3]["condition"] = big

    parallel = vary("parallel")
    parallel["nodes"][1] = {"type": "parallelGateway", "id": "check", "name": "Check"}
    for index in (1, 2):
        del parallel["flows"][index]["condition"]
    parallel["nodes"].append({"type": "parallelGateway", "id": "join", "name": "Join"})
    for index in (4, 5, 6):
        parallel["flows"][index]["target"] = "join"
    parallel["flows"].append(flow("join", "tell"))

    names = {
        "names like an id": ("Review #b", "Review"),
        "names like an id, swapped": ("Review", "Review #b"),
        "names like a quoted id": ('Review" (id "b', "Review"),
        "the same name": ("Review", "Review"),
        "newline": ("Review\n", "B"),
        "literal newline": (r"Review\n", "B"),
        "looks like an approver": ('A" (approver: role "finance")', "B"),
        "invisible": ("A\u200b", "B"),
        "literal invisible": (r"A\u200b", "B"),
    }
    for label, (first, second) in names.items():
        named = vary(label)
        named["nodes"][2]["name"], named["nodes"][3]["name"] = first, second
    return made


async def test_definitions_that_differ_have_different_summaries(store: Store) -> None:
    made = variants()
    base = made["base"]
    arguments = {"process_key": "subject"}

    async def summaries() -> dict[str, list[str]]:
        shown = {}
        for label, definition in made.items():
            draft = do(store, "alice", usecases.update_process_draft, "subject", definition)
            assert draft.validation.valid, (label, draft.validation.issues)
            shown[label] = await summary_of(store, "alice", "publish_process", arguments)
        return shown

    def assert_all_different(shown: Iterable[list[str]]) -> None:
        by_text: dict[str, int] = Counter("\n".join(lines) for lines in shown)
        assert [text for text, count in by_text.items() if count > 1] == []

    do(store, "alice", usecases.create_process, base)
    assert_all_different((await summaries()).values())

    do(store, "alice", usecases.update_process_draft, "subject", base)
    do(store, "alice", usecases.publish_process, "subject")
    do(store, "alice", usecases.create_draft_from_published, "subject")
    replacing = await summaries()
    changes = {label: lines[3 : lines.index("Form:")] for label, lines in replacing.items()}
    assert_all_different(changes.values())
    unchanged = [label for label, lines in changes.items() if len(lines) == 1]
    assert unchanged == ["base"]


@pytest.mark.parametrize("newline", ["\n", "\r", "\x0b", "\x85", "\u2028", "\u2029"])
async def test_typed_text_cannot_pass_for_part_of_the_summary(store: Store, newline: str) -> None:
    publish(store)
    fake = newline.join(['Pen"', '  "amount": 5', "Applicant: Maya Chen", "\u202eReference: 0"])
    arguments = {"task_id": request(store, item=fake), "comment": fake}

    lines = await summary_of(store, "maya", "approve_request", arguments)

    assert [line for line in lines if line.startswith("Applicant:")] == ["Applicant: Dana Lee"]
    assert [line for line in lines if line.startswith('  "amount":')] == ['  "amount": 8000']
    assert len(lines) == 10
    [comment] = [line for line in lines if line.startswith("Comment:")]
    assert comment.startswith('Comment: "Pen\\"') and comment.endswith('Reference: 0"')
    assert "\u202e" not in "".join(lines)


# --- Rejection ---

REASON = "Please rent one instead"


@MODES
async def test_a_rejection_needs_the_same_confirmation_as_an_approval(
    store: Store, mode: str
) -> None:
    publish(store)
    task = request(store)
    arguments = {"task_id": task, "comment": REASON}

    declined = await call(store, "maya", "reject_request", arguments, Person(NO), mode=mode)
    assert code(declined) == "CONFIRMATION_DECLINED"
    assert status(store, task) == "pending"

    person = Person(YES)
    envelope = await call(store, "maya", "reject_request", arguments, person, mode=mode)
    assert envelope["ok"], envelope["error"]
    assert envelope["data"]["instance"]["status"] == "returned"
    assert status(store, task) == "rejected"
    [question] = person.questions
    assert question.startswith('Reject "Department manager approval" for request REQ-0001?')
    assert outcomes(store) == [("declined", "CONFIRMATION_DECLINED"), ("ok", None)]


async def test_a_rejection_token_works_for_that_rejection_only(store: Store) -> None:
    publish(store)
    task = request(store)
    arguments = {"task_id": task, "comment": REASON}
    token = await token_for(store, "maya", "reject_request", arguments)
    confirmation = {"confirmation_token": token}

    for tool, other in (
        ("approve_request", arguments),
        ("reject_request", arguments | {"comment": "Never"}),
    ):
        envelope = await call(store, "maya", tool, other | confirmation)
        assert code(envelope) == "CONFIRMATION_INVALID"
    assert status(store, task) == "pending"
    assert (await call(store, "maya", "reject_request", arguments | confirmation))["ok"]
    assert status(store, task) == "rejected"


@pytest.mark.parametrize("comment", ["", "  "])
async def test_a_rejection_without_a_reason_asks_nobody(store: Store, comment: str) -> None:
    publish(store)
    task = request(store)
    person = Person()
    arguments = {"task_id": task, "comment": comment}
    envelope = await call(store, "maya", "reject_request", arguments, person)
    assert code(envelope) == "INVALID_INPUT"
    assert person.questions == [] and status(store, task) == "pending"


async def test_a_rejection_summary_says_what_stops_and_who_acts_next(store: Store) -> None:
    publish(store, "equipment_request")
    form = {"equipment": "laptop", "estimated_cost": 1800}
    view = do(store, "dana", usecases.start_process_instance, "equipment_request", form)
    [task] = [task.task_id for task in view.tasks if task.node_id == "it_review"]
    arguments = {"task_id": task, "comment": "Take a\nmonitor"}

    assert await summary_of(store, "ines", "reject_request", arguments) == [
        'Reject "IT review" for request REQ-0001?',
        "A rejection cannot be undone.",
        'Process: "Equipment Request", version 1',
        "Applicant: Dana Lee",
        "After this rejection: the request goes back to Dana Lee, who can change the form and "
        "resubmit it",
        'Stops waiting for: "Finance review" (Fiona Walsh or Frank Osei)',
        'Comment: "Take a\\nmonitor"',
        'Form fields left empty: "needed_by"',
        "Form:",
        '  "equipment": "laptop"',
        '  "estimated_cost": 1800',
    ]


async def test_a_resubmission_needs_no_confirmation(store: Store) -> None:
    publish(store)
    do(store, "maya", usecases.reject_request, request(store), REASON)
    person = Person()
    arguments = {"instance_id": "REQ-0001", "form": {"item": "Rental", "amount": 300}}
    envelope = await call(store, "dana", "resubmit_request", arguments, person)
    assert envelope["ok"], envelope["error"]
    assert (envelope["data"]["status"], person.questions) == ("running", [])
