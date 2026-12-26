"""What a client can read by URI and complete, and that it is never more than the tools show."""

import json
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import anyio
import pytest
from databases import execute, held
from definitions import PURCHASE, purchase
from mcp import Client, MCPError, types
from office import Office, over_http, signed_in

from flowforge.__main__ import find_principal
from flowforge.calls import App
from flowforge.core.directory import UserId
from flowforge.identity import FixedTokens
from flowforge.policy import ADMIN_ONLY, POLICY, READ_ONLY
from flowforge.server import build_server
from flowforge.store import AuditEntry, Store, list_audit
from flowforge.usecases.resources import ACTIONS

pytestmark = pytest.mark.anyio

APPLICANT, APPROVER, UNRELATED, ADMIN = USERS = ("dana", "maya", "ines", "alice")
SECRET = "secret_plan"  # a process that has only a draft
MODES = pytest.mark.parametrize("mode", ["auto", "legacy"])
TRANSPORTS = pytest.mark.parametrize("transport", ["in process", "http"])

SCHEMA = "flowforge://schema/definition"
PROCESSES = "flowforge://processes"
PUBLISHED = f"flowforge://processes/{PURCHASE}/versions/1"
DRAFT = f"flowforge://processes/{PURCHASE}/versions/2"
SECRET_DRAFT = f"flowforge://processes/{SECRET}/versions/1"
REQUEST = "flowforge://requests/REQ-0001"
TIMELINE = "flowforge://requests/REQ-0001/timeline"
INBOX = "flowforge://users/maya/inbox"

EVERYONE = set(USERS)
READERS = {
    SCHEMA: EVERYONE,
    PROCESSES: EVERYONE,
    PUBLISHED: EVERYONE,
    DRAFT: {ADMIN},
    SECRET_DRAFT: {ADMIN},
    REQUEST: {APPLICANT, APPROVER, ADMIN},
    TIMELINE: {APPLICANT, APPROVER, ADMIN},
    INBOX: {APPROVER, ADMIN},
}
# The tool whose name the audit row has, and its target.
AUDITED: dict[str, tuple[str, str | None, str | None]] = {
    SCHEMA: ("get_definition_schema", None, None),
    PROCESSES: ("get_process", None, None),
    PUBLISHED: ("get_process", "process", PURCHASE),
    DRAFT: ("get_process", "process", PURCHASE),
    SECRET_DRAFT: ("get_process", "process", SECRET),
    REQUEST: ("get_instance", "instance", "REQ-0001"),
    TIMELINE: ("get_instance", "instance", "REQ-0001"),
    INBOX: ("list_pending_approvals", None, None),
}
# A thing that some may not see, and one of the same kind that does not exist.
HIDDEN = [
    (DRAFT, DRAFT.replace("/2", "/7")),
    (SECRET_DRAFT, SECRET_DRAFT.replace(SECRET, "no_such_plan")),
    (REQUEST, REQUEST.replace("0001", "0777")),
    (TIMELINE, TIMELINE.replace("0001", "0777")),
    (INBOX, INBOX.replace("maya", "nobody")),
]


@pytest.fixture
def filled(office: Office) -> Office:
    """REQ-0001 by dana waits for maya. The process has a draft too, and another only a draft."""
    office.buy()
    office.ok("alice", "create_draft_from_published", process_key=PURCHASE)
    office.ok("alice", "create_process", definition=purchase() | {"key": SECRET})
    return office


@asynccontextmanager
async def clients(
    store: Store, transport: str, mode: Any, users: tuple[str, ...] = USERS
) -> AsyncIterator[dict[str, Client]]:
    """One for each user. Over HTTP, one server has them all."""
    async with AsyncExitStack() as stack:
        desk = {}
        if transport == "http":
            tokens = FixedTokens({f"token-of-{user}": UserId(user) for user in users})
            url = stack.enter_context(over_http(build_server(App(store, tokens))))
            for user in users:
                client = signed_in(url, f"token-of-{user}", mode=mode)
                desk[user] = await stack.enter_async_context(client)
        else:
            for user in users:
                app = App(store, find_principal(store, UserId(user)))
                client = Client(build_server(app), mode=mode)
                desk[user] = await stack.enter_async_context(client)
        yield desk


async def read(client: Client, uri: str) -> Any:
    [content] = (await client.read_resource(uri)).contents
    assert isinstance(content, types.TextResourceContents)
    assert (content.uri, content.mime_type) == (uri, "application/json")
    return json.loads(content.text)


async def refusal(client: Client, uri: str) -> types.ErrorData:
    with pytest.raises(MCPError) as caught:
        await client.read_resource(uri)
    return caught.value.error


async def complete(client: Client, argument: str, value: str = "", **filled: str) -> list[str]:
    ref = types.ResourceTemplateReference(type="ref/resource", uri="flowforge://requests/{id}")
    given = {"name": argument, "value": value}
    return list((await client.complete(ref, given, filled)).completion.values)


def audit(store: Store) -> list[AuditEntry]:
    with store.read() as tx:
        return list_audit(tx)


def as_user(office: Office, user: str, uri: str) -> Any:
    async def once() -> Any:
        async with clients(office.store, "in process", "auto", (user,)) as one:
            return await read(one[user], uri)

    return anyio.run(once)


# --- What there is ---


@TRANSPORTS
@MODES
async def test_every_resource_is_listed_with_what_an_agent_needs(
    store: Store, transport: str, mode: str
) -> None:
    async with clients(store, transport, mode, ("dana",)) as one:
        fixed = await one["dana"].list_resources()
        templates = await one["dana"].list_resource_templates()

    assert {str(resource.uri): resource.name for resource in fixed.resources} == {
        SCHEMA: "definition_schema",
        PROCESSES: "processes",
    }
    assert {template.uri_template: template.name for template in templates.resource_templates} == {
        "flowforge://processes/{process_key}/versions/{version_no}": "process_version",
        "flowforge://requests/{instance_id}": "request",
        "flowforge://requests/{instance_id}/timeline": "request_timeline",
        "flowforge://users/{user_id}/inbox": "user_inbox",
    }
    for one_of_them in [*fixed.resources, *templates.resource_templates]:
        assert one_of_them.title and one_of_them.mime_type == "application/json"
        assert one_of_them.description and "Next:" in one_of_them.description
        assert "\n    " not in one_of_them.description


async def test_a_client_may_keep_the_lists_but_nothing_that_it_read(filled: Office) -> None:
    async with clients(filled.store, "in process", "auto", ("dana",)) as one:
        dana = one["dana"]
        for listed in (await dana.list_resources(), await dana.list_resource_templates()):
            assert (listed.ttl_ms, listed.cache_scope) == (3_600_000, "public")
        for uri in (SCHEMA, REQUEST):
            content = await dana.read_resource(uri)
            assert (content.ttl_ms, content.cache_scope) == (0, "private")


# --- Who may read it, and what the audit log has ---


@TRANSPORTS
@MODES
async def test_a_resource_shows_what_the_tools_show_that_user_and_every_read_is_audited(
    filled: Office, transport: str, mode: str
) -> None:
    async with clients(filled.store, transport, mode) as desk:
        for uri, readers in READERS.items():
            tool, *target = AUDITED[uri]
            for user, client in desk.items():
                before = len(audit(filled.store))
                if user in readers:
                    assert await read(client, uri)
                    end = ("ok", None)
                else:
                    assert (await refusal(client, uri)).code == types.INVALID_PARAMS
                    end = ("failed", "NOT_FOUND")
                [row] = audit(filled.store)[before:]
                assert (row.actor_id, row.tool) == (user, tool)
                assert [row.target_type, row.target_id] == target
                assert (row.outcome, row.error_code) == end
                assert row.detail is not None and row.detail["resource"] == uri


@TRANSPORTS
@MODES
async def test_what_is_hidden_cannot_be_told_from_what_does_not_exist(
    filled: Office, transport: str, mode: str
) -> None:
    async with clients(filled.store, transport, mode) as desk:
        for hidden, missing in HIDDEN:
            [(name, other)] = [
                (a, b) for a, b in zip(hidden.split("/"), missing.split("/"), strict=True) if a != b
            ]
            for user in EVERYONE - READERS[hidden]:
                before = len(audit(filled.store))
                errors = [await refusal(desk[user], uri) for uri in (hidden, missing)]
                rows = [asdict(row) | {"at": None} for row in audit(filled.store)[before:]]
                for one, two in (
                    [error.model_dump_json() for error in errors],
                    [json.dumps(row) for row in rows],
                ):
                    assert one.replace(name, other) == two.replace(name, other)
                    assert name in one and other in two


@pytest.mark.parametrize("user", USERS)
async def test_the_list_of_processes_has_drafts_only_for_admins(filled: Office, user: str) -> None:
    async with clients(filled.store, "in process", "auto", (user,)) as one:
        listed = await read(one[user], PROCESSES)
    bought = {"key": PURCHASE, "name": "Purchase Approval", "published_version": 1}
    secret = {"key": SECRET, "name": "Purchase Approval", "published_version": None}
    expected = [bought | {"draft_version": None}]
    if user == ADMIN:
        expected = [bought | {"draft_version": 2}, secret | {"draft_version": 1}]
    assert listed == {"processes": expected, "note": None}


@pytest.mark.parametrize("version", ["7", "01", "+1", "one", "1.0", "9" * 5000])
async def test_a_version_number_that_nobody_has_is_not_found(filled: Office, version: str) -> None:
    async with clients(filled.store, "in process", "auto", ("dana",)) as one:
        error = await refusal(one["dana"], PUBLISHED.removesuffix("1") + version)
    assert error.code == types.INVALID_PARAMS and "The newest one is 1." in error.message


async def test_a_refusal_says_what_to_do(filled: Office) -> None:
    async with clients(filled.store, "in process", "auto", (UNRELATED,)) as one:
        assert "search_requests" in (await refusal(one[UNRELATED], REQUEST)).message
        assert f"users/{UNRELATED}/inbox" in (await refusal(one[UNRELATED], INBOX)).message
        assert PURCHASE in (await refusal(one[UNRELATED], SECRET_DRAFT)).message


# --- What is in it ---


def test_a_resource_has_the_same_as_its_tool(filled: Office) -> None:
    assert as_user(filled, "ines", SCHEMA) == filled.ok("ines", "get_definition_schema")
    assert as_user(filled, "dana", REQUEST) == filled.show("dana")
    waiting = filled.ok("maya", "list_pending_approvals")
    assert waiting["total_waiting"] == 1
    assert as_user(filled, "maya", INBOX) == as_user(filled, "alice", INBOX) == waiting
    process = filled.ok("alice", "get_process", process_key=PURCHASE)
    assert as_user(filled, "dana", PUBLISHED) == process["current"]
    assert as_user(filled, "alice", DRAFT) == process["draft"]


def test_an_older_version_stays_readable(filled: Office) -> None:
    before = as_user(filled, "dana", PUBLISHED)
    filled.ok("alice", "publish_process", process_key=PURCHASE)
    assert as_user(filled, "dana", PUBLISHED) == before
    assert as_user(filled, "dana", DRAFT)["status"] == "published"


def test_a_full_inbox_says_who_can_get_the_rest(filled: Office) -> None:
    for _ in range(20):
        filled.buy()
    inbox = as_user(filled, "alice", INBOX)
    assert (len(inbox["items"]), inbox["total_waiting"]) == (20, 21)
    assert "Only maya can get the next ones" in inbox["note"]
    assert f'after "{inbox["items"][-1]["task_id"]}"' in inbox["note"]


def test_the_timeline_tells_the_story_of_a_request(countersigned: Office) -> None:
    office = countersigned
    office.transfer("fiona", "marcus", comment="I am away")
    office.ok("dana", "remind_approvers", instance_id="REQ-0001")
    office.reject("frank", "Too expensive")
    office.resubmit(7000)
    for user in ("marcus", "frank"):
        office.approve(user)
    office.show("dana")  # a look-up is not an event
    events = as_user(office, "dana", TIMELINE)["events"]

    told = [
        (event["actor_id"], event["action"], event["step"], event["to"], event["comment"])
        for event in events
    ]
    manager, finance = "Department manager approval", "Finance review"
    assert told == [
        ("dana", "started", None, [], None),
        ("maya", "approved", manager, [], None),
        ("fiona", "transferred", finance, ["marcus"], "I am away"),
        ("dana", "reminded", None, ["frank", "marcus"], None),
        ("frank", "rejected", finance, [], "Too expensive"),
        ("dana", "resubmitted", None, [], None),
        ("marcus", "approved", finance, [], None),
        ("frank", "approved", finance, [], None),
    ]
    assert [event["status"] for event in events] == [
        *["running"] * 4, "returned", *["running"] * 2, "completed",
    ]  # fmt: skip
    assert events[0]["then_asked"] == [{"step": manager, "user_ids": ["maya"]}]
    assert events[1]["then_asked"] == [{"step": finance, "user_ids": ["fiona", "frank"]}]
    assert events[5]["form_changes"] == {"amount": {"before": 8000, "after": 7000}}
    assert [people["user_ids"] for people in events[-1]["then_notified"]] == [["olivia"]]
    assert [event["at"] for event in events] == sorted(event["at"] for event in events)


def test_a_repeated_start_is_not_an_event(office: Office) -> None:
    form = {"item": "Oscilloscope", "amount": 8000}
    for _ in range(2):
        office.ok(
            "dana", "start_process_instance", process_key=PURCHASE, form=form, idempotency_key="k"
        )
    [event] = as_user(office, "dana", TIMELINE)["events"]
    assert event["action"] == "started"


def test_many_repeated_starts_leave_every_event_in_the_timeline(office: Office) -> None:
    form = {"item": "Oscilloscope", "amount": 8000}
    start = {"process_key": PURCHASE, "form": form, "idempotency_key": "k"}
    for _ in range(2):
        office.ok("dana", "start_process_instance", **start)
    repeat_row(office, "json_extract(detail, '$.is_replay')")
    timeline = as_user(office, "dana", TIMELINE)
    assert [event["action"] for event in timeline["events"]] == ["started"]
    assert timeline["note"] is None

    async def explained() -> Any:
        async with clients(office.store, "in process", "auto", ("dana",)) as one:
            result = await one["dana"].get_prompt("explain_request", {"instance_id": "REQ-0001"})
        embedded = result.messages[-1].content
        assert isinstance(embedded, types.EmbeddedResource)
        assert isinstance(embedded.resource, types.TextResourceContents)
        return json.loads(embedded.resource.text)

    assert anyio.run(explained) == timeline


def repeat_row(office: Office, condition: str) -> None:
    """Now 100 calls were like the one for which this holds."""
    execute(
        office.path,
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 99) "
        "INSERT INTO audit_log (at, actor_id, tool, target_type, target_id, outcome, detail) "
        "SELECT at, actor_id, tool, target_type, target_id, outcome, detail FROM audit_log, n "
        f"WHERE {condition}",
    )


def test_a_long_timeline_has_its_newest_events_and_says_so(filled: Office) -> None:
    filled.ok("dana", "remind_approvers", instance_id="REQ-0001")
    assert as_user(filled, "dana", TIMELINE)["note"] is None
    repeat_row(filled, "tool = 'remind_approvers'")
    timeline = as_user(filled, "dana", TIMELINE)
    assert [event["action"] for event in timeline["events"]] == ["reminded"] * 100
    assert "newest 100" in timeline["note"] and "get_audit_log" in timeline["note"]


def test_the_timeline_knows_every_tool_that_changes_a_request() -> None:
    changing = {name for name, roles in POLICY.items() if roles != ADMIN_ONLY} - READ_ONLY
    assert ACTIONS.keys() == changing


# --- When the database is busy or broken ---


async def test_nothing_is_shown_without_its_audit_row(filled: Office, path: Path) -> None:
    rows = len(audit(filled.store))
    impatient = Store(path, busy_timeout=0.05)
    async with clients(impatient, "in process", "auto", ("dana",)) as one:
        with held(path):
            for uri in (REQUEST, INBOX):  # one that dana may read, and one that is refused
                busy = await refusal(one["dana"], uri)
                assert busy.code == types.INTERNAL_ERROR
                assert "Try the same call again shortly." in busy.message
        assert len(audit(filled.store)) == rows

        execute(path, "ALTER TABLE audit_log RENAME TO misplaced")
        for uri in (REQUEST, INBOX):
            failed = await refusal(one["dana"], uri)
            assert failed.code == types.INTERNAL_ERROR
            assert "The server failed unexpectedly" in failed.message


# --- Completion ---


@pytest.fixture
def two_requests(filled: Office) -> Office:
    """REQ-0002 by olivia waits for marcus, so neither dana nor maya can see it."""
    filled.buy(user="olivia")
    return filled


@TRANSPORTS
@MODES
async def test_completion_has_only_what_the_user_can_see(
    two_requests: Office, transport: str, mode: str
) -> None:
    store = two_requests.store
    before = len(audit(store))
    async with clients(store, transport, mode) as desk:
        ids = {user: await complete(desk[user], "instance_id") for user in USERS}
        keys = {user: await complete(desk[user], "process_key") for user in USERS}
        versions = {
            user: [
                await complete(desk[user], "version_no", process_key=key)
                for key in (PURCHASE, SECRET, "no_such_plan")
            ]
            for user in USERS
        }
    others = {APPLICANT, APPROVER, UNRELATED}
    assert ids == {
        APPLICANT: ["REQ-0001"],
        APPROVER: ["REQ-0001"],
        UNRELATED: [],
        ADMIN: ["REQ-0002", "REQ-0001"],
    }
    assert keys == {user: [PURCHASE] for user in others} | {ADMIN: [PURCHASE, SECRET]}
    assert versions == {user: [["1"], [], []] for user in others} | {ADMIN: [["2", "1"], ["1"], []]}
    assert len(audit(store)) == before  # it leaves no row


async def test_completion_goes_by_the_beginning_and_the_name_of_the_argument(
    filled: Office,
) -> None:
    async with clients(filled.store, "in process", "auto", (ADMIN,)) as one:
        alice = one[ADMIN]
        assert await complete(alice, "instance_id", "req-00") == ["REQ-0001"]
        for nothing in ("0001", "REQ-0002", "%", "REQ_"):
            assert await complete(alice, "instance_id", nothing) == []
        assert await complete(alice, "process_key", "Sec") == [SECRET]
        assert await complete(alice, "version_no", "2", process_key=PURCHASE) == ["2"]
        assert await complete(alice, "version_no") == []
        assert await complete(alice, "user_id") == []

        prompt = types.PromptReference(type="ref/prompt", name="any")
        result = await alice.complete(prompt, {"name": "instance_id", "value": ""})
        assert result.completion.values == ["REQ-0001"]


@pytest.fixture
def crowded(filled: Office) -> Office:
    """150 more requests by dana and 150 more processes that have only a draft."""
    count = "WITH RECURSIVE n(i) AS (SELECT 2 UNION ALL SELECT i + 1 FROM n WHERE i < 151) "
    execute(
        filled.path,
        f"{count} INSERT INTO instances "
        "(id, version_id, applicant_id, status, form, round, next_seq) "
        "SELECT printf('REQ-%04d', i), version_id, applicant_id, 'completed', form, 1, 1 "
        "FROM instances, n WHERE id = 'REQ-0001'",
        f"{count} INSERT INTO processes (key, name) SELECT printf('plan_%03d', i), 'Plan' FROM n",
    )
    return filled


async def test_no_list_is_longer_than_a_hundred(crowded: Office) -> None:
    ref = types.PromptReference(type="ref/prompt", name="any")
    async with clients(crowded.store, "in process", "auto", (APPLICANT, ADMIN)) as desk:
        for user, argument, first in (
            (APPLICANT, "instance_id", "REQ-0151"),
            (ADMIN, "instance_id", "REQ-0151"),
            (ADMIN, "process_key", "plan_002"),
        ):
            given = {"name": argument, "value": ""}
            completion = (await desk[user].complete(ref, given)).completion
            assert (len(completion.values), completion.values[0]) == (100, first)
            assert completion.has_more and completion.total is None

        processes = await read(desk[ADMIN], PROCESSES)
        assert len(processes["processes"]) == 100
        assert "Only the first 100 of 152 processes" in processes["note"]


def test_the_instructions_name_every_template_for_a_client_that_cannot_list_them() -> None:
    """One real client lists only the resources without arguments, and guessed a wrong address."""
    from flowforge import resources
    from flowforge.tools import INSTRUCTIONS

    for template in (
        resources.PROCESS_VERSION,
        resources.REQUEST,
        resources.REQUEST_TIMELINE,
        resources.USER_INBOX,
    ):
        assert template in INSTRUCTIONS
