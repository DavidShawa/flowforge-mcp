"""Trying a draft on past requests, beside the published version."""

import sqlite3
import threading
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

import anyio
import pytest
from databases import dump, execute
from definitions import PURCHASE, purchase
from mcp import Client
from office import Office, over_http, signed_in

from bench import seed
from bench.dataset import Dataset
from flowforge.__main__ import find_principal
from flowforge.calls import App
from flowforge.core.directory import UserId
from flowforge.examples import load_example
from flowforge.identity import FixedTokens
from flowforge.server import build_server
from flowforge.store import Store

FINANCE = {"node_id": "finance_review", "name": "Finance review", "kind": "approval"}


def redraft(office: Office, definition: dict[str, Any]) -> None:
    """Opens a draft when there is none."""
    office.call("alice", "create_draft_from_published", process_key=definition["key"])
    office.ok("alice", "update_process_draft", process_key=definition["key"], definition=definition)


def backtest(office: Office, key: str = PURCHASE, **more: Any) -> Any:
    before = office.dump()
    report = office.ok("alice", "backtest_draft", process_key=key, **more)
    assert office.dump() == before
    return report


def requests(tried: int, **others: int) -> dict[str, int]:
    names = "same_path other_path only_draft_refuses only_published_refuses both_refuse".split()
    assert tried == sum(others.values())
    return {"tried": tried} | dict.fromkeys(names, 0) | others


def node(definition: dict[str, Any], node_id: str) -> dict[str, Any]:
    [found] = [node for node in definition["nodes"] if node["id"] == node_id]
    assert isinstance(found, dict)
    return found


# --- What it counts ---


def test_a_moved_limit_is_counted_for_the_requests_between_the_old_and_the_new(
    office: Office,
) -> None:
    for amount in (3000, 5000, 7000, 8000, 10_000, 12_000):
        office.buy(amount)
    redraft(office, purchase(10_000))

    assert backtest(office) == {
        "process_key": PURCHASE,
        "published_version": 1,
        "draft_version": 2,
        "requests": requests(6, same_path=3, other_path=3),
        "added_steps": [],
        "removed_steps": [FINANCE | {"requests": 3}],
        "changed_steps": [],
        "draft_refusals": [],
        "examples": [
            {
                "instance_id": "REQ-0005",
                "applicant_id": "dana",
                "requests_like_this": 3,
                "condition_values": {"amount": 10_000},
                "added_steps": [],
                "removed_steps": ["finance_review"],
                "changed_steps": [],
                "draft_refuses": [],
                "published_refuses": [],
            }
        ],
        "note": None,
    }

    redraft(office, purchase(4000))
    report = backtest(office)
    assert report["requests"] == requests(6, same_path=5, other_path=1)
    assert (report["added_steps"], report["removed_steps"]) == ([FINANCE | {"requests": 1}], [])


def test_a_draft_that_is_a_copy_changes_nothing(office: Office) -> None:
    office.buy()
    office.ok("alice", "create_draft_from_published", process_key=PURCHASE)
    report = backtest(office)
    assert report["requests"] == requests(1, same_path=1)
    assert report["examples"] == []


def test_a_new_required_field_and_a_step_without_an_approver_are_refusals(office: Office) -> None:
    office.buy(3000)
    office.buy(8000)
    office.buy(8000, user="evan")
    draft = purchase()
    node(draft, "finance_review")["assignee"] = {"kind": "user", "user_id": "dana"}
    redraft(office, draft)
    report = backtest(office)
    assert report["requests"] == requests(3, same_path=1, other_path=1, only_draft_refuses=1)
    nobody = 'Nobody other than the applicant can approve "Finance review".'
    assert report["draft_refusals"] == [{"reason": nobody, "requests": 1}]
    assert report["changed_steps"] == [FINANCE | {"requests": 1}]  # evan would have to ask dana

    draft = purchase()
    draft["form_fields"] += [{"name": "cost_center", "type": "string"}]
    redraft(office, draft)
    report = backtest(office)
    assert report["requests"] == requests(3, only_draft_refuses=3)
    missing = 'Field "cost_center": This field is required.'
    assert report["draft_refusals"] == [{"reason": missing, "requests": 3}]
    assert [example["draft_refuses"] for example in report["examples"]] == [[missing]]


def test_other_people_or_another_completion_or_notification_is_another_path(office: Office) -> None:
    office.buy(3000)
    office.buy(8000)
    redraft(office, purchase(countersigned=True))
    report = backtest(office)
    assert report["requests"] == requests(2, same_path=1, other_path=1)
    assert report["changed_steps"] == [FINANCE | {"requests": 1}]

    draft = purchase()
    node(draft, "notify_office")["recipients"] = {"kind": "applicant"}
    redraft(office, draft)
    report = backtest(office)
    assert report["requests"] == requests(2, other_path=2)
    [step] = report["changed_steps"]
    assert (step["node_id"], step["kind"], step["requests"]) == ("notify_office", "notification", 2)


def test_a_corrected_request_is_tried_with_the_form_that_it_started_with(
    office: Office, path: Path
) -> None:
    office.buy(8000)
    office.reject("maya", "Too expensive")
    office.resubmit(3000)
    redraft(office, purchase(10_000))
    report = backtest(office)
    assert report["requests"] == requests(1, other_path=1)
    assert report["examples"][0]["condition_values"] == {"amount": 8000}
    assert report["note"] is None

    # Without its log, only the corrected form is known.
    execute(path, "DELETE FROM audit_log_stats", "DELETE FROM audit_log")
    report = backtest(office)
    assert report["requests"] == requests(1, same_path=1)
    assert "1 of the requests" in report["note"] and "corrected" in report["note"]


def test_a_request_of_an_older_version_meets_the_two_versions_of_today(office: Office) -> None:
    office.buy(8000)
    second = purchase()
    second["form_fields"] = [f for f in second["form_fields"] if f["name"] != "justification"]
    second["form_fields"] += [{"name": "cost_center", "type": "string"}]
    redraft(office, second)
    office.ok("alice", "publish_process", process_key=PURCHASE)
    redraft(office, second)
    report = backtest(office)
    assert (report["published_version"], report["draft_version"]) == (2, 3)
    assert report["requests"] == requests(1, both_refuse=1)
    assert report["draft_refusals"] == report["examples"] == []  # the draft is not the cause

    redraft(office, purchase())
    report = backtest(office)
    assert report["requests"] == requests(1, only_published_refuses=1)
    assert len(report["examples"][0]["published_refuses"]) == 1


def requiring(*names: str) -> dict[str, Any]:
    definition = purchase()
    definition["form_fields"] += [{"name": name, "type": "string"} for name in names]
    return definition


def test_what_only_the_draft_asks_for_is_shown_when_both_versions_refuse(office: Office) -> None:
    """A request of version 1 has neither field. That it lacks the second is due to the draft."""
    office.buy(8000)
    redraft(office, requiring("field_a"))
    office.ok("alice", "publish_process", process_key=PURCHASE)
    first, second = (f'Field "{name}": This field is required.' for name in ("field_a", "field_b"))

    for asked_for, by_draft in (("field_b",), [second]), (("field_a", "field_b"), [first, second]):
        redraft(office, requiring(*asked_for))
        report = backtest(office)
        assert report["requests"] == requests(1, both_refuse=1)
        assert report["draft_refusals"] == [{"reason": second, "requests": 1}]
        [example] = report["examples"]
        assert (example["draft_refuses"], example["published_refuses"]) == (by_draft, [first])


def test_a_step_with_another_name_that_nobody_can_approve_is_no_new_reason(office: Office) -> None:
    office.buy(8000)
    both = purchase()
    node(both, "finance_review")["assignee"] = {"kind": "user", "user_id": "dana"}
    redraft(office, both)
    office.ok("alice", "publish_process", process_key=PURCHASE)
    node(both, "finance_review")["name"] = "Budget review"
    redraft(office, both)
    report = backtest(office)
    assert report["requests"] == requests(1, both_refuse=1)
    assert report["draft_refusals"] == report["examples"] == []


def test_a_value_for_a_field_that_the_draft_drops_refuses_nothing(office: Office) -> None:
    form = {"item": "Desk", "amount": 100, "justification": "Old one broke"}
    office.ok("dana", "start_process_instance", process_key=PURCHASE, form=form)
    draft = purchase()
    draft["form_fields"] = [f for f in draft["form_fields"] if f["name"] != "justification"]
    redraft(office, draft)
    assert backtest(office)["requests"] == requests(1, same_path=1)


def test_the_newest_requests_are_tried_and_the_note_says_how_to_try_more(office: Office) -> None:
    for amount in (8000, 3000, 3000):
        office.buy(amount)
    redraft(office, purchase(10_000))
    report = backtest(office, limit=2)
    assert report["requests"] == requests(2, same_path=2)
    assert "newest 2 of 3" in report["note"] and "raise limit" in report["note"]


def laddered(steps: int) -> dict[str, Any]:
    """The purchase process with one more review for each full 1,000 of the amount."""
    definition = purchase()
    for flow in definition["flows"]:
        if flow["target"] == "notify_office":
            flow["target"] = "check_1"
    for n in range(1, steps + 1):
        after = f"check_{n + 1}" if n < steps else "notify_office"
        finance = {"kind": "role", "role": "finance"}
        definition["nodes"] += [
            {"type": "exclusiveGateway", "id": f"check_{n}", "name": f"Check {n}",
             "default_flow": f"skip_{n}"},
            {"type": "userTask", "id": f"review_{n}", "name": f"Review {n}", "assignee": finance},
        ]  # fmt: skip
        over = {"field": "amount", "op": "gte", "value": n * 1000}
        definition["flows"] += [
            {"id": f"take_{n}", "source": f"check_{n}", "target": f"review_{n}", "condition": over},
            {"id": f"skip_{n}", "source": f"check_{n}", "target": after},
            {"id": f"done_{n}", "source": f"review_{n}", "target": after},
        ]
    return definition


def test_there_are_five_examples_at_most_and_the_most_frequent_come_first(office: Office) -> None:
    for amount in (500, 1000, 2000, 3000, 3000, 3001, 4000, 5000, 6000, 6000):
        office.buy(amount)
    redraft(office, laddered(6))
    report = backtest(office)
    assert report["requests"] == requests(10, same_path=1, other_path=9)
    counted = {step["node_id"]: step["requests"] for step in report["added_steps"]}
    assert counted == {
        "review_1": 9, "review_2": 8, "review_3": 7, "review_4": 4, "review_5": 3, "review_6": 2,
    }  # fmt: skip
    examples = report["examples"]
    assert [example["requests_like_this"] for example in examples] == [3, 2, 1, 1, 1]
    assert (examples[0]["instance_id"], examples[0]["condition_values"]) == (
        "REQ-0006",
        {"amount": 3001},
    )
    assert examples[0]["added_steps"] == ["review_1", "review_2", "review_3"]


# --- What it refuses ---


def test_every_refusal_says_what_to_do_next(office: Office) -> None:
    def refused(code: str, key: str = PURCHASE, **more: Any) -> str:
        error = office.refused("alice", "backtest_draft", code, process_key=key, **more)
        return str(error["message"])

    assert "create_draft_from_published" in refused("INVALID_STATE")
    office.ok("alice", "create_draft_from_published", process_key=PURCHASE)
    message = refused("INVALID_STATE")
    assert "Nobody has started" in message and "simulate_request" in message
    office.ok("alice", "create_process", definition=load_example("equipment_request"))
    message = refused("INVALID_STATE", "equipment_request")
    assert "never published" in message and "simulate_request" in message
    assert PURCHASE in refused("NOT_FOUND", "holidays")
    for limit in (0, 1001):
        assert "1 to 1000" in refused("INVALID_INPUT", limit=limit)

    office.buy()
    broken = purchase()
    broken["flows"][2]["condition"]["field"] = "total"
    redraft(office, broken)
    refused("VALIDATION_FAILED")


@pytest.mark.parametrize("user", ["dana", "maya", "frank", "ines"])
def test_only_an_admin_may_try_a_draft_on_the_requests_of_others(office: Office, user: str) -> None:
    office.buy()
    redraft(office, purchase(10_000))
    office.refused(user, "backtest_draft", "PERMISSION_DENIED", process_key=PURCHASE)


def test_the_audit_row_has_the_counts_and_no_form(office: Office) -> None:
    office.buy(8000, item="Secret prototype")
    redraft(office, purchase(10_000))
    backtest(office)
    [row] = office.ok("alice", "get_audit_log", tool="backtest_draft")["rows"]
    assert (row["actor_id"], row["target_type"], row["target_id"], row["outcome"]) == (
        "alice",
        "process",
        PURCHASE,
        "ok",
    )
    assert row["detail"] == {
        "version_no": 2,
        "version_status": "draft",
        "backtest": requests(1, other_path=1),
    }


# --- Many requests ---


@pytest.fixture(scope="module")
def filled(tmp_path_factory: pytest.TempPathFactory) -> Dataset:
    """More than a thousand purchases, and a draft that moves the limit from 5,000 to 10,000."""
    dataset = Dataset(tmp_path_factory.mktemp("backtest"))
    seed.fill(dataset, 7, 2000, 10_000)
    redraft(Office(dataset.database), purchase(10_000))
    return dataset


def server(store: Store) -> Any:
    return build_server(App(store, find_principal(store, UserId("alice"))))


def expected(path: Path, limit: int) -> Counter[str]:
    """From the tables alone: a corrected request has its first form in its first resubmission."""
    query = """
        SELECT amount > 5000 AND amount <= 10000 FROM (
            SELECT coalesce(
                (SELECT json_extract(e.value, '$.before.amount')
                 FROM audit_log a, json_each(a.detail, '$.events') e
                 WHERE a.target_id = i.id AND a.tool = 'resubmit_request' AND a.outcome = 'ok'
                   AND json_extract(e.value, '$.type') = 'InstanceResubmitted'
                 ORDER BY a.id LIMIT 1),
                json_extract(i.form, '$.amount')) AS amount
            FROM instances i JOIN process_versions v ON v.id = i.version_id
            WHERE v.process_key = 'purchase_approval'
            ORDER BY length(i.id) DESC, i.id DESC LIMIT ?)
    """
    with closing(sqlite3.connect(path)) as conn:
        return Counter("other" if row[0] else "same" for row in conn.execute(query, [limit]))


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_a_thousand_requests_report_their_progress_and_are_counted_right(
    filled: Dataset, mode: Any
) -> None:
    told: list[tuple[float, float | None, str | None]] = []

    async def note(done: float, total: float | None, message: str | None) -> None:
        told.append((done, total, message))

    async def call() -> Any:
        async with Client(server(filled.store()), mode=mode) as client:
            arguments = {"process_key": PURCHASE, "limit": 1000}
            answer = await client.call_tool("backtest_draft", arguments, progress_callback=note)
            return answer.structured_content

    report = anyio.run(call)["data"]
    assert told == [
        (done, 1000, f"Tried {done} of 1000 past requests") for done in range(50, 1001, 50)
    ]
    right = expected(filled.database, 1000)
    assert right["other"] and right["same"]
    assert report["requests"] == requests(1000, same_path=right["same"], other_path=right["other"])
    assert report["removed_steps"] == [FINANCE | {"requests": right["other"]}]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("http", [False, True])
def test_a_cancelled_run_leaves_nothing_behind(
    filled: Dataset, mode: Any, http: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Not even an audit row, because nobody gets an answer."""
    before = dump(filled.database)
    told: list[float] = []

    async def cancelled(client: Client) -> None:
        with anyio.CancelScope() as scope:

            async def stop(done: float, _total: float | None, _message: str | None) -> None:
                told.append(done)
                scope.cancel()

            arguments = {"process_key": PURCHASE, "limit": 1000}
            await client.call_tool("backtest_draft", arguments, progress_callback=stop)
        assert scope.cancelled_caught

    async def in_process() -> None:
        async with Client(server(filled.store()), mode=mode) as client:
            await cancelled(client)

    async def signed(url: str) -> None:
        async with signed_in(url, "secret", mode=mode) as client:
            await cancelled(client)

    if http:
        store = filled.store()
        tokens = FixedTokens({"secret": UserId("alice")})
        with over_http(build_server(App(store, tokens))) as url:
            anyio.run(signed, url)
    else:
        anyio.run(in_process)
    for thread in threading.enumerate():
        if "worker" in thread.name:  # of a tool, which can outlive its server
            thread.join(10)
            assert not thread.is_alive()
    assert told and told[-1] < 1000
    assert dump(filled.database) == before
    assert "failed unexpectedly" not in caplog.text
