import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from flowforge.core.directory import Principal, UserId
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.examples import load_example
from flowforge.store import Store, Tx, load_directory
from flowforge.usecases import (
    Done,
    InstanceView,
    approve_request,
    create_draft_from_published,
    create_process,
    get_definition_schema,
    get_instance,
    get_process,
    list_pending_approvals,
    publish_process,
    reject_request,
    resubmit_request,
    start_process_instance,
    update_process_draft,
    validate_process,
)

UseCase = Callable[..., Done[Any]]


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "flowforge.db"


@pytest.fixture
def store(path: Path) -> Store:
    store = Store(path)
    store.initialize()
    return store


def principal(tx: Tx, user_id: str) -> Principal:
    user = load_directory(tx).users[UserId(user_id)]
    return Principal(user.id, user.roles, user.department_id)


def done(store: Store, user_id: str, usecase: UseCase, *args: Any) -> Done[Any]:
    with store.write() as tx:
        return usecase(tx, principal(tx, user_id), *args)


def call(store: Store, user_id: str, usecase: UseCase, *args: Any) -> Any:
    return done(store, user_id, usecase, *args).data


def preview(store: Store, user_id: str, usecase: UseCase, *args: Any) -> Any:
    with store.preview() as tx:
        return usecase(tx, principal(tx, user_id), *args).data


def refused(store: Store, user_id: str, usecase: UseCase, *args: Any) -> DomainError:
    with pytest.raises(DomainError) as caught:
        call(store, user_id, usecase, *args)
    return caught.value


def dump(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return list(conn.iterdump())


def notified(path: Path) -> list[tuple[str, str]]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            "SELECT instance_id, recipient_id FROM notifications ORDER BY id"
        ).fetchall()


def purchase(threshold: float = 5000) -> dict[str, Any]:
    raw = load_example("purchase_approval")
    [conditional] = [flow for flow in raw["flows"] if "condition" in flow]
    conditional["condition"]["value"] = threshold
    return raw


def straight(key: str, *steps: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """A definition without branches: start, the steps, end."""
    nodes = [
        {"type": "startEvent", "id": "start", "name": "Start"},
        *steps,
        {"type": "endEvent", "id": "end", "name": "End"},
    ]
    flows = [
        {"id": f"flow_{i}", "source": a["id"], "target": b["id"]}
        for i, (a, b) in enumerate(zip(nodes, nodes[1:], strict=False))
    ]
    return {"key": key, "name": key, "form_fields": [], "nodes": nodes, "flows": flows} | changes


def publish(store: Store, definition: dict[str, Any]) -> None:
    call(store, "alice", create_process, definition)
    call(store, "alice", publish_process, definition["key"])


def start_purchase(store: Store, amount: int, applicant: str = "dana") -> InstanceView:
    form = {"item": "Oscilloscope", "amount": amount}
    view: InstanceView = call(store, applicant, start_process_instance, "purchase_approval", form)
    return view


def inbox(store: Store, user_id: str) -> list[str]:
    return [item.task_id for item in call(store, user_id, list_pending_approvals).items]


def at(view: InstanceView) -> list[str]:
    return [node.node_id for node in view.current_nodes]


# --- The two example processes, end to end ---


def test_a_purchase_of_8000_goes_through_the_manager_and_finance(store: Store, path: Path) -> None:
    draft = call(store, "alice", create_process, purchase())
    assert (draft.process_key, draft.version_no) == ("purchase_approval", 1)
    assert draft.validation.valid and draft.validation.issues == []
    call(store, "alice", publish_process, "purchase_approval")

    request = start_purchase(store, 8000)
    assert request.instance_id == "REQ-0001"
    assert (request.applicant_id, request.applicant_name) == ("dana", "Dana Lee")
    assert request.form == {"item": "Oscilloscope", "amount": 8000}
    assert (request.status, at(request)) == ("running", ["manager_approval"])
    [manager_task] = request.tasks
    assert manager_task.candidates == ["maya"]

    [item] = call(store, "maya", list_pending_approvals).items
    assert item.model_dump() == {
        "task_id": manager_task.task_id,
        "node_name": "Department manager approval",
        "instance_id": "REQ-0001",
        "process_name": "Purchase Approval",
        "applicant_name": "Dana Lee",
        "form": {"item": "Oscilloscope", "amount": 8000},
        "transferred_to_you_by": None,
        "times_reminded": 0,
        "last_reminded_at": None,
    }
    assert inbox(store, "fiona") == inbox(store, "dana") == []

    approved = call(store, "maya", approve_request, manager_task.task_id, "  Needed for the lab ")
    assert (approved.node_name, approved.comment, approved.notified) == (
        "Department manager approval",
        "Needed for the lab",
        [],
    )
    assert at(approved.instance) == ["finance_review"]
    first, finance_task = approved.instance.tasks
    assert (first.status, first.acted_by, first.comment) == (
        "approved",
        "maya",
        "Needed for the lab",
    )
    assert (finance_task.status, finance_task.candidates) == ("pending", ["fiona", "frank"])
    assert inbox(store, "maya") == []
    assert inbox(store, "fiona") == inbox(store, "frank") == [finance_task.task_id]

    final = call(store, "frank", approve_request, finance_task.task_id)
    assert final.notified == ["olivia"]
    assert (final.instance.status, at(final.instance)) == ("completed", [])
    assert inbox(store, "fiona") == []
    assert notified(path) == [("REQ-0001", "olivia")]
    assert call(store, "dana", get_instance, "REQ-0001") == final.instance


def test_a_purchase_of_3000_skips_finance(store: Store, path: Path) -> None:
    publish(store, purchase())
    request = start_purchase(store, 3000)

    approved = call(store, "maya", approve_request, request.tasks[0].task_id)

    assert approved.instance.status == "completed"
    assert [task.node_id for task in approved.instance.tasks] == ["manager_approval"]
    assert inbox(store, "fiona") == []
    assert notified(path) == [("REQ-0001", "olivia")]


@pytest.mark.parametrize("order", [("ines", "frank"), ("frank", "ines")])
def test_equipment_waits_for_both_reviews_in_either_order(
    store: Store, order: tuple[str, str]
) -> None:
    publish(store, load_example("equipment_request"))
    form = {"equipment": "laptop", "estimated_cost": 1800}
    request = call(store, "dana", start_process_instance, "equipment_request", form)
    assert sorted(at(request)) == ["finance_review", "it_review"]
    assert {task.node_id: task.candidates for task in request.tasks} == {
        "it_review": ["ines", "ivan"],
        "finance_review": ["fiona", "frank"],
    }

    first, second = order
    [task_id] = inbox(store, first)
    halfway = call(store, first, approve_request, task_id).instance
    waiting = {"ines": "it_review", "frank": "finance_review"}[second]
    assert halfway.status == "running"
    assert at(halfway) == [waiting]  # not the join, where nobody has to act

    [task_id] = inbox(store, second)
    assert call(store, second, approve_request, task_id).instance.status == "completed"


def test_an_instance_can_complete_at_once(store: Store, path: Path) -> None:
    managers = {"kind": "role", "role": "manager"}
    notice = {"type": "sendTask", "id": "notice", "name": "Notice", "recipients": managers}
    publish(store, straight("announcement", notice))

    result = done(store, "dana", start_process_instance, "announcement", {})

    view = result.data
    assert (view.status, view.current_nodes, view.tasks) == ("completed", [], [])
    managers_by_id = ["fiona", "ivan", "marcus", "maya"]
    assert notified(path) == [("REQ-0001", user) for user in managers_by_id]
    [told] = view.notifications
    assert (told.node_id, told.node_name, told.recipients) == ("notice", "Notice", managers_by_id)
    [event] = [event for event in result.detail["events"] if event["type"] == "Notified"]
    assert event["recipients"] == managers_by_id


# --- Versions ---


def test_a_running_request_keeps_the_threshold_it_started_with(store: Store) -> None:
    publish(store, purchase(5000))
    before = start_purchase(store, 8000)

    draft = call(store, "alice", create_draft_from_published, "purchase_approval")
    assert (draft.version_no, draft.validation.valid) == (2, True)
    renamed = purchase(10_000) | {"name": "Purchase Approval 2027"}
    call(store, "alice", update_process_draft, "purchase_approval", renamed)
    assert start_purchase(store, 8000).version_no == 1  # an unpublished draft changes nothing
    published = call(store, "alice", publish_process, "purchase_approval")
    assert (published.version_no, published.replaces_version) == (2, 1)
    assert published.name == "Purchase Approval 2027"
    after = start_purchase(store, 8000)

    old = call(store, "maya", approve_request, before.tasks[0].task_id).instance
    new = call(store, "maya", approve_request, after.tasks[0].task_id).instance

    assert (old.version_no, old.process_name, at(old)) == (
        1,
        "Purchase Approval",
        ["finance_review"],
    )
    assert (new.version_no, new.process_name, new.status) == (
        2,
        "Purchase Approval 2027",
        "completed",
    )


def test_a_mistake_is_saved_reported_refused_fixed_and_published(store: Store) -> None:
    broken = purchase()
    [flow] = [flow for flow in broken["flows"] if "condition" in flow]
    flow["condition"]["field"] = "total"

    saved = call(store, "alice", create_process, broken).validation
    assert not saved.valid
    [issue] = saved.issues
    assert (issue.code, issue.element_id) == ("UNKNOWN_FIELD", "to_finance")
    assert call(store, "alice", validate_process, "purchase_approval") == saved
    stored = call(store, "alice", get_process, "purchase_approval").draft
    assert '"Finance review" (approver: role "finance") [if "total" > 5000]' in stored.outline[2]

    error = refused(store, "alice", publish_process, "purchase_approval")
    assert error.code == ErrorCode.VALIDATION_FAILED
    assert error.details == {"issues": [issue.model_dump(mode="json")]}
    json.dumps(error.details)
    assert call(store, "alice", get_process, "purchase_approval").current is None

    fixed = call(store, "alice", update_process_draft, "purchase_approval", purchase())
    assert (fixed.version_no, fixed.validation.valid) == (1, True)
    assert call(store, "alice", validate_process, "purchase_approval").valid
    published = call(store, "alice", publish_process, "purchase_approval")
    assert (published.version_no, published.replaces_version) == (1, None)


def test_drafts_that_cannot_be_saved(store: Store, path: Path) -> None:
    call(store, "alice", create_process, purchase())
    before = dump(path)

    malformed = refused(store, "alice", create_process, purchase() | {"key": "Not A Key"})
    mismatch = refused(store, "alice", update_process_draft, "other", purchase())
    unknown = refused(store, "alice", update_process_draft, "other", purchase() | {"key": "other"})
    repeated = refused(store, "alice", create_process, purchase())
    assert "update_process_draft" in repeated.message
    assert "create_draft_from_published" in repeated.message

    assert malformed.code == mismatch.code == ErrorCode.INVALID_INPUT
    for error in (malformed, mismatch):
        assert error.details and [i["path"] for i in error.details["issues"]] == [["key"]]
    assert unknown.code == ErrorCode.NOT_FOUND
    assert repeated.code == ErrorCode.INVALID_STATE
    assert dump(path) == before


def test_draft_steps_need_the_right_state(store: Store) -> None:
    key = "purchase_approval"
    for usecase in (validate_process, publish_process, create_draft_from_published):
        assert refused(store, "alice", usecase, key).code == ErrorCode.NOT_FOUND

    call(store, "alice", create_process, purchase())
    error = refused(store, "alice", create_draft_from_published, key)
    assert error.code == ErrorCode.INVALID_STATE and "publish_process" in error.message
    form = {"item": "Desk", "amount": 100}
    error = refused(store, "alice", start_process_instance, key, form)
    assert error.code == ErrorCode.INVALID_STATE and "publish_process" in error.message

    call(store, "alice", publish_process, key)
    no_draft = [
        refused(store, "alice", validate_process, key),
        refused(store, "alice", publish_process, key),
        refused(store, "alice", update_process_draft, key, purchase()),
    ]
    for error in no_draft:
        assert error.code == ErrorCode.INVALID_STATE
        assert "create_draft_from_published" in error.message

    call(store, "alice", create_draft_from_published, key)
    error = refused(store, "alice", create_draft_from_published, key)
    assert error.code == ErrorCode.INVALID_STATE and "update_process_draft" in error.message


# --- Who may do what ---


def test_only_a_candidate_approves_and_only_once(store: Store, path: Path) -> None:
    publish(store, purchase())
    call(store, "maya", approve_request, start_purchase(store, 8000).tasks[0].task_id)
    [finance_task] = inbox(store, "fiona")
    before = dump(path)

    for user in ("maya", "alice", "dana"):  # earlier approver, admin, applicant
        error = refused(store, user, approve_request, finance_task)
        assert error.code == ErrorCode.NOT_ASSIGNEE
    # An outsider does not learn that the task exists.
    assert refused(store, "evan", approve_request, finance_task).code == ErrorCode.NOT_FOUND
    assert refused(store, "fiona", approve_request, "REQ-0001-T99").code == ErrorCode.NOT_FOUND
    assert dump(path) == before

    call(store, "fiona", approve_request, finance_task)
    for user in ("fiona", "frank"):
        error = refused(store, user, approve_request, finance_task)
        assert error.code == ErrorCode.INVALID_STATE


def test_a_request_id_in_place_of_a_task_id_gets_a_hint(store: Store) -> None:
    publish(store, purchase())
    start_purchase(store, 8000)

    exists = refused(store, "evan", approve_request, "REQ-0001")
    missing = refused(store, "evan", approve_request, "REQ-0002")

    assert exists.code == missing.code == ErrorCode.NOT_FOUND
    assert "request" in exists.message and "list_pending_approvals" in exists.message
    assert exists.message == missing.message.replace("REQ-0002", "REQ-0001")
    assert exists.details == missing.details
    other = refused(store, "evan", approve_request, "REQ-0001-T9")
    assert "request id" not in other.message and "list_pending_approvals" in other.message

    swapped = refused(store, "dana", get_instance, "REQ-0001-T2")
    assert swapped.message.endswith("Its request id is REQ-0001.")


def test_an_applicant_who_has_the_role_cannot_approve_their_own_request(store: Store) -> None:
    publish(store, purchase())
    request = start_purchase(store, 8000, applicant="frank")
    call(store, "fiona", approve_request, request.tasks[0].task_id)

    [finance_task] = inbox(store, "fiona")
    assert inbox(store, "frank") == []
    error = refused(store, "frank", approve_request, finance_task)
    assert error.code == ErrorCode.NOT_ASSIGNEE


def test_a_request_nobody_else_can_approve_is_not_started(store: Store, path: Path) -> None:
    publish(store, purchase())
    before = dump(path)

    form = {"item": "Desk", "amount": 100}
    error = refused(store, "maya", start_process_instance, "purchase_approval", form)

    assert error.code == ErrorCode.NO_ASSIGNEE
    assert dump(path) == before


def test_a_form_that_does_not_fit_is_refused(store: Store) -> None:
    publish(store, purchase())
    form = {"item": "Desk", "amount": "100"}
    error = refused(store, "dana", start_process_instance, "purchase_approval", form)
    assert error.code == ErrorCode.INVALID_INPUT
    assert error.details and [i["path"] for i in error.details["issues"]] == ["amount"]


def test_a_request_is_visible_to_those_involved_and_to_admins(store: Store) -> None:
    publish(store, purchase())
    request = start_purchase(store, 8000)
    missing = refused(store, "evan", get_instance, "REQ-9999")
    assert missing.code == ErrorCode.NOT_FOUND

    def sees(user_id: str) -> bool:
        try:
            view = call(store, user_id, get_instance, "REQ-0001")
        except DomainError as error:
            assert error.code == missing.code
            assert error.message == missing.message.replace("REQ-9999", "REQ-0001")
            assert error.details == missing.details
            return False
        assert view.instance_id == "REQ-0001"
        return True

    everyone = ("alice", "dana", "evan", "maya", "fiona", "frank", "ivan", "olivia")
    assert {user for user in everyone if sees(user)} == {"alice", "dana", "maya"}

    call(store, "maya", approve_request, request.tasks[0].task_id)
    call(store, "frank", approve_request, inbox(store, "frank")[0])
    # Fiona was a candidate but did not act, and Maya's part is over.
    assert {user for user in everyone if sees(user)} == {"alice", "dana", "maya", "fiona", "frank"}


def test_drafts_are_visible_to_admins_only(store: Store) -> None:
    key = "purchase_approval"
    missing = refused(store, "dana", get_process, "no_such_process")
    call(store, "alice", create_process, purchase())

    seen = call(store, "alice", get_process, key)
    assert seen.current is None
    assert (seen.draft.version_no, seen.draft.status) == (1, "draft")
    form = {"item": "Desk", "amount": 100}
    for error in (
        refused(store, "dana", get_process, key),
        refused(store, "dana", start_process_instance, key, form),
    ):
        assert (error.code, error.details) == (ErrorCode.NOT_FOUND, missing.details)
        assert error.message == missing.message.replace("no_such_process", key)
    error = refused(store, "alice", start_process_instance, key, form)
    assert error.code == ErrorCode.INVALID_STATE

    call(store, "alice", publish_process, key)
    call(store, "alice", create_draft_from_published, key)
    for_admin = call(store, "alice", get_process, key)
    for_dana = call(store, "dana", get_process, key)
    assert (for_admin.current.version_no, for_admin.draft.version_no) == (1, 2)
    assert for_dana.current == for_admin.current
    assert for_dana.current.status == "published"
    assert for_dana.draft is None


def test_a_process_has_the_name_of_its_draft_until_it_is_published(store: Store) -> None:
    key = "purchase_approval"
    call(store, "alice", create_process, purchase())
    call(store, "alice", update_process_draft, key, purchase() | {"name": "Buying"})
    assert call(store, "alice", get_process, key).name == "Buying"

    call(store, "alice", publish_process, key)
    call(store, "alice", create_draft_from_published, key)
    call(store, "alice", update_process_draft, key, purchase() | {"name": "Procurement"})
    assert call(store, "alice", get_process, key).name == "Buying"


def test_an_unknown_process_key_comes_back_with_the_keys_that_exist(store: Store) -> None:
    form = {"item": "Desk", "amount": 100}

    def known(user_id: str, usecase: UseCase, *args: Any) -> Any:
        error = refused(store, user_id, usecase, "purchase", *args)
        assert error.code == ErrorCode.NOT_FOUND and error.details
        processes = error.details["known_processes"]
        assert all(process["key"] in error.message for process in processes)
        return processes

    assert known("dana", get_process) == known("alice", get_process) == []

    publish(store, purchase())
    call(store, "alice", create_process, load_example("equipment_request") | {"name": "Gear"})
    purchases = {"key": "purchase_approval", "name": "Purchase Approval"}
    assert known("dana", get_process) == known("dana", start_process_instance, form) == [purchases]
    missing = refused(store, "dana", get_process, "purchase")
    hidden = refused(store, "dana", get_process, "equipment_request")
    assert hidden.message == missing.message.replace("'purchase'", "'equipment_request'")
    assert hidden.details == missing.details
    everything = [{"key": "equipment_request", "name": "Gear"}, purchases]
    for usecase, *args in (
        (get_process,),
        (start_process_instance, form),
        (update_process_draft, purchase() | {"key": "purchase"}),
        (validate_process,),
        (publish_process,),
        (create_draft_from_published,),
    ):
        assert known("alice", usecase, *args) == everything


def test_pending_approvals_are_oldest_first(store: Store) -> None:
    publish(store, purchase())
    for applicant in ("dana", "evan", "dana"):
        start_purchase(store, 8000, applicant)

    items = call(store, "maya", list_pending_approvals).items
    assert [(item.instance_id, item.applicant_name) for item in items] == [
        ("REQ-0001", "Dana Lee"),
        ("REQ-0002", "Evan Park"),
        ("REQ-0003", "Dana Lee"),
    ]
    call(store, "maya", approve_request, items[1].task_id)
    assert inbox(store, "maya") == [items[0].task_id, items[2].task_id]


# --- What a confirmation is bound to ---


def test_a_preview_returns_what_the_real_run_returns_and_changes_nothing(
    store: Store, path: Path
) -> None:
    def check(user_id: str, usecase: UseCase, *args: Any) -> Any:
        before = dump(path)
        previews = [preview(store, user_id, usecase, *args).model_dump_json() for _ in range(2)]
        assert dump(path) == before
        real = call(store, user_id, usecase, *args)
        assert dump(path) != before
        assert previews == [real.model_dump_json()] * 2
        return real

    call(store, "alice", create_process, purchase())
    check("alice", publish_process, "purchase_approval")
    request = start_purchase(store, 8000)
    manager_step = check("maya", approve_request, request.tasks[0].task_id, "Fine")
    check("frank", approve_request, manager_step.instance.tasks[1].task_id)


def test_the_publish_view_is_the_same_for_the_same_definition(store: Store) -> None:
    call(store, "alice", create_process, purchase())
    before = preview(store, "alice", publish_process, "purchase_approval")

    relaxed = purchase()
    relaxed["form_fields"][0]["required"] = False
    call(store, "alice", update_process_draft, "purchase_approval", relaxed)
    after = preview(store, "alice", publish_process, "purchase_approval")
    assert after.outline == before.outline
    assert after.form != before.form
    assert after.definition_sha256 != before.definition_sha256

    # The same definition with its JSON keys in another order is the same definition.
    reordered = dict(reversed(purchase().items()))
    call(store, "alice", update_process_draft, "purchase_approval", reordered)
    assert preview(store, "alice", publish_process, "purchase_approval") == before


def test_the_publish_view_lists_what_changed_since_the_version_it_replaces(store: Store) -> None:
    call(store, "alice", create_process, purchase())
    first = call(store, "alice", publish_process, "purchase_approval")
    assert (first.removed, first.added) == ([], [])

    call(store, "alice", create_draft_from_published, "purchase_approval")
    same = preview(store, "alice", publish_process, "purchase_approval")
    assert (same.removed, same.added) == ([], [])

    changed = purchase(10_000) | {"name": "Purchases"}
    changed["form_fields"][0]["required"] = False
    changed["form_fields"].append({"name": "size", "type": "enum", "options": ["S", "L"]})
    call(store, "alice", update_process_draft, "purchase_approval", changed)
    view = preview(store, "alice", publish_process, "purchase_approval")
    to_finance = 'choice "Amount above 5,000 USD?" -> approval "Finance review"'
    assert view.removed == [
        'process "Purchase Approval"',
        'field "item": string, required',
        f'{to_finance} (approver: role "finance") [if "amount" > 5000]',
    ]
    assert view.added == [
        'process "Purchases"',
        'field "item": string, optional',
        'field "size": enum, required, one of "S", "L"',
        f'{to_finance} (approver: role "finance") [if "amount" > 10000]',
    ]


# --- Outline ---


def test_the_outline_shows_every_flow_condition_and_approver(store: Store) -> None:
    call(store, "alice", create_process, purchase())
    view = call(store, "alice", publish_process, "purchase_approval")
    manager = 'approval "Department manager approval"'
    check = 'choice "Amount above 5,000 USD?"'
    finance = 'approval "Finance review"'
    office = 'notification "Notify office administration"'
    assert view.outline == [
        f'start "Request submitted" -> {manager} (approver: applicant\'s manager)',
        f"{manager} -> {check}",
        f'{check} -> {finance} (approver: role "finance") [if "amount" > 5000]',
        f'{check} -> {office} (notifies: user "olivia") [default]',
        f'{finance} -> {office} (notifies: user "olivia")',
        f'{office} -> end "Approved"',
    ]
    assert view.form == [
        'field "item": string, required',
        'field "amount": number, required, at least 0.01',
        'field "justification": string, optional',
    ]


def test_the_outline_shows_parallel_branches_as_parallel(store: Store) -> None:
    call(store, "alice", create_process, load_example("equipment_request"))
    draft = call(store, "alice", get_process, "equipment_request").draft
    fork, join = 'fork "Review in parallel"', 'join "Both reviews done"'
    assert draft.outline == [
        f'start "Request submitted" -> {fork}',
        f'{fork} -> approval "IT review" (approver: role "it") [in parallel]',
        f'{fork} -> approval "Finance review" (approver: role "finance") [in parallel]',
        f'approval "IT review" -> {join} (waits for all branches)',
        f'approval "Finance review" -> {join} (waits for all branches)',
        f'{join} -> end "Approved"',
    ]


def test_the_outline_numbers_conditions_because_the_first_that_holds_wins(store: Store) -> None:
    raw = purchase()
    condition = {"field": "amount", "op": "gt", "value": 1000}
    flow = {"id": "middle", "source": "amount_check", "target": "finance_review"}
    raw["flows"].append(flow | {"condition": condition})
    call(store, "alice", create_process, raw)

    outline = call(store, "alice", get_process, "purchase_approval").draft.outline

    assert outline[1].endswith("(takes the first condition that holds)")
    assert outline[2].endswith('[condition 1: "amount" > 5000]')
    assert outline[3].endswith("[default]")
    assert outline[-1].endswith('[condition 2: "amount" > 1000]')


def test_the_outline_of_a_broken_draft_hides_nothing(store: Store) -> None:
    review = {"type": "userTask", "name": "Review", "assignee": {"kind": "role", "role": "it"}}
    broken = straight("broken", review | {"id": "first"}, review | {"id": "second"})
    condition = {"field": "size", "op": "in", "value": ["5000", 5000]}
    broken["flows"][2] |= {"target": "nowhere", "condition": condition}

    call(store, "alice", create_process, broken)

    first, second = 'approval "Review" (id "first")', 'approval "Review" (id "second")'
    assert call(store, "alice", get_process, "broken").draft.outline == [
        f'start "Start" -> {first} (approver: role "it")',
        f'{first} -> {second} (approver: role "it")',
        f'{second} -> missing node "nowhere" [if "size" in ["5000", 5000]]',
    ]


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ('Say "yes"', r'"Say \"yes\""'),
        ("A\nB", r'"A\nB"'),
        (r"A\nB", r'"A\\nB"'),
        ("A\u202eB", r'"A\u202eB"'),  # reverses the text after it
        ("A\u200bB", r'"A\u200bB"'),  # has no width
        ("A\u3164B", r'"A\u3164B"'),  # a letter that looks like a space
        ("A\ufe0fB", r'"A\ufe0fB"'),  # a variation selector, which shows nothing
        ("Prüfung 审批", '"Prüfung 审批"'),
    ],
)
def test_the_outline_escapes_what_a_reader_cannot_see(store: Store, name: str, shown: str) -> None:
    step = {"type": "userTask", "id": "a", "name": name}
    rule = {"assignee": {"kind": "applicant_manager"}}
    call(store, "alice", create_process, straight("named", step | rule))
    outline = call(store, "alice", get_process, "named").draft.outline
    assert outline[1] == f'approval {shown} -> end "End"'


# --- Schema ---


def test_the_schema_example_can_be_submitted_as_returned(store: Store) -> None:
    view = call(store, "alice", get_definition_schema).model_dump(mode="json")
    assert view["roles"] == ["admin", "employee", "manager", "finance", "it"]
    assert set(view["json_schema"]["properties"]) == set(view["example"])
    assert call(store, "alice", create_process, view["example"]).validation.valid


def test_the_schema_example_shows_everything_without_giving_the_demo_away(store: Store) -> None:
    example = call(store, "alice", get_definition_schema).example
    demo = Path(__file__).parent.parent.joinpath("docs/demo.md").read_text("utf-8")
    assert example.key not in demo and example.name not in demo
    assert {node.type for node in example.nodes} == {
        "startEvent",
        "userTask",
        "exclusiveGateway",
        "parallelGateway",
        "sendTask",
        "endEvent",
    }

    publish(store, example.model_dump(mode="json"))
    form = {"supplier": "Northwind Optics", "category": "goods", "annual_spend": 20_000}

    def reviews(personal_data: bool) -> list[list[str]]:
        """Who is asked at each stage until the request is complete."""
        answers = form | {"handles_personal_data": personal_data}
        view = call(store, "dana", start_process_instance, example.key, answers)
        stages = []
        while view.status == "running":
            stages.append(at(view))
            for task in [task for task in view.tasks if task.status == "pending"]:
                view = call(store, task.candidates[0], approve_request, task.task_id).instance
        return stages

    parallel = ["contract_review", "account_setup"]
    assert reviews(False) == [["manager_approval"], parallel]
    assert reviews(True) == [["privacy_review"], ["manager_approval"], parallel]


def test_the_advice_in_the_schema_matches_the_validator(store: Store) -> None:
    schema = call(store, "alice", get_definition_schema).json_schema
    assert (
        "Exclusive branches must meet at one node before a parallel fork" in (schema["description"])
    )

    def branches_then_fork(*between: dict[str, Any]) -> list[str]:
        """Two exclusive branches lead to `between`, whose last node forks to two reviews."""
        ids = [node["id"] for node in between]
        nodes = [
            {"type": "startEvent", "id": "start", "name": "Start"},
            {"type": "exclusiveGateway", "id": "big", "name": "Big?", "default_flow": "no"},
            *between,
            *(
                {
                    "type": "userTask",
                    "id": role,
                    "name": role,
                    "assignee": {"kind": "role", "role": role},
                }
                for role in ("it", "finance")
            ),
            {"type": "parallelGateway", "id": "join", "name": "Join"},
            {"type": "endEvent", "id": "end", "name": "End"},
        ]
        big = {"field": "amount", "op": "gt", "value": 5000}
        flows = [
            {"id": "begin", "source": "start", "target": "big"},
            {"id": "yes", "source": "big", "target": ids[0], "condition": big},
            {"id": "no", "source": "big", "target": ids[0]},
            *(
                {"id": f"{a}_out", "source": a, "target": b}
                for a, b in zip(ids, ids[1:], strict=False)
            ),
            {"id": "to_it", "source": ids[-1], "target": "it"},
            {"id": "to_finance", "source": ids[-1], "target": "finance"},
            {"id": "it_done", "source": "it", "target": "join"},
            {"id": "finance_done", "source": "finance", "target": "join"},
            {"id": "finish", "source": "join", "target": "end"},
        ]
        definition = {
            "key": f"process_{'_'.join(ids)}",
            "name": "Branches, then a fork",
            "form_fields": [{"name": "amount", "type": "number"}],
            "nodes": nodes,
            "flows": flows,
        }
        report = call(store, "alice", create_process, definition).validation
        return [issue.code for issue in report.issues]

    fork = {"type": "parallelGateway", "id": "fork", "name": "Fork"}
    parallel = {"type": "parallelGateway", "id": "meet_parallel", "name": "Meet"}
    exclusive = {
        "type": "exclusiveGateway",
        "id": "meet",
        "name": "Meet",
        "default_flow": "meet_out",
    }
    assert branches_then_fork(fork) == ["MIXED_PARALLEL_GATEWAY"]
    assert branches_then_fork(parallel, fork) == ["PARALLEL_JOIN_STARVED"]
    assert branches_then_fork(exclusive, fork) == []


def test_one_gateway_can_require_a_step_in_either_of_two_cases(store: Store) -> None:
    raw = purchase(5000)
    second_case = {"field": "item", "op": "eq", "value": "Laser"}
    raw["flows"].append(
        {
            "id": "laser",
            "source": "amount_check",
            "target": "finance_review",
            "condition": second_case,
        }
    )
    publish(store, raw)
    call(store, "dana", start_process_instance, "purchase_approval", {"item": "Laser", "amount": 1})
    [task_id] = inbox(store, "maya")
    assert at(call(store, "maya", approve_request, task_id).instance) == ["finance_review"]


# --- What the audit row gets ---


def test_audit_details_explain_what_happened(store: Store) -> None:
    created = done(store, "alice", create_process, purchase())
    published = done(store, "alice", publish_process, "purchase_approval")
    form = {"item": "Oscilloscope", "amount": 8000}
    started = done(store, "dana", start_process_instance, "purchase_approval", form)
    task_id = started.data.tasks[0].task_id
    approved = done(store, "maya", approve_request, task_id, " Fine ")

    for result in (created, published):
        assert (result.target_type, result.target_id) == ("process", "purchase_approval")
        assert result.detail["version_no"] == 1
        assert result.detail["definition_sha256"] == published.data.definition_sha256
    for result in (started, approved):
        assert (result.target_type, result.target_id) == ("instance", "REQ-0001")
        assert (result.detail["process_key"], result.detail["version_no"]) == (
            "purchase_approval",
            1,
        )
    for result in (created, published, started, approved):
        assert json.loads(json.dumps(result.detail)) == result.detail

    assert (approved.detail["task_id"], approved.detail["comment"]) == (task_id, "Fine")
    assert approved.detail["events"] == [
        {
            "type": "TaskApproved",
            "task_id": task_id,
            "node_id": "manager_approval",
            "actor": "maya",
        },
        {
            "type": "FlowTaken",
            "flow_id": "to_check",
            "source": "manager_approval",
            "target": "amount_check",
        },
        {
            "type": "FlowTaken",
            "flow_id": "to_finance",
            "source": "amount_check",
            "target": "finance_review",
        },
        {
            "type": "TaskCreated",
            "task_id": approved.data.instance.tasks[1].task_id,
            "node_id": "finance_review",
            "candidates": ["fiona", "frank"],
        },
    ]


def test_a_blank_comment_counts_as_none(store: Store) -> None:
    publish(store, purchase())
    task_id = start_purchase(store, 3000).tasks[0].task_id
    result = done(store, "maya", approve_request, task_id, " \n ")
    assert result.data.comment is None
    assert result.data.instance.tasks[0].comment is None
    assert result.detail["comment"] is None


# --- Reject and resubmit ---


def with_everyone_in_finance() -> dict[str, Any]:
    raw = purchase()
    [step] = [node for node in raw["nodes"] if node["id"] == "finance_review"]
    step["completion"] = "all"
    return raw


def task_of(store: Store, user_id: str) -> str:
    [task_id] = inbox(store, user_id)
    return task_id


def returned_purchase(store: Store) -> InstanceView:
    """Returned by maya, the manager of dana."""
    publish(store, purchase())
    start_purchase(store, 3000)
    view: InstanceView = call(
        store, "maya", reject_request, task_of(store, "maya"), " Which model? "
    ).instance
    return view


def test_the_applicant_learns_from_the_request_why_it_came_back_and_what_to_do(
    store: Store,
) -> None:
    view = returned_purchase(store)
    assert call(store, "dana", get_instance, "REQ-0001") == view
    assert (view.status, view.round, view.current_nodes) == ("returned", 1, [])
    assert view.returned is not None
    assert (view.returned.node_name, view.returned.rejected_by, view.returned.comment) == (
        "Department manager approval",
        "maya",
        "Which model?",
    )
    for needed in ("Dana Lee", "resubmit_request", "REQ-0001", "whole form"):
        assert needed in view.returned.next_step
    assert inbox(store, "maya") == []

    form = {"item": "Oscilloscope MX4", "amount": 2900}
    again = call(store, "dana", resubmit_request, "REQ-0001", form)
    assert again == call(store, "dana", get_instance, "REQ-0001")
    assert (again.status, again.round, again.returned) == ("running", 2, None)
    assert again.form == form
    assert [(t.round, t.status, t.comment) for t in again.tasks] == [
        (1, "rejected", "Which model?"),
        (2, "pending", None),
    ]
    final = call(store, "maya", approve_request, task_of(store, "maya")).instance
    assert (final.status, final.round) == ("completed", 2)


def test_a_rejected_branch_shows_which_tasks_it_cancelled(store: Store) -> None:
    publish(store, load_example("equipment_request"))
    form = {"equipment": "laptop", "estimated_cost": 1800}
    call(store, "dana", start_process_instance, "equipment_request", form)
    rejected = task_of(store, "ines")
    view = call(store, "ines", reject_request, rejected, "Take a monitor").instance

    assert {t.node_id: (t.status, t.cancelled_by) for t in view.tasks} == {
        "it_review": ("rejected", None),
        "finance_review": ("cancelled", rejected),
    }
    assert inbox(store, "fiona") == inbox(store, "ivan") == []
    call(store, "dana", resubmit_request, "REQ-0001", form)
    assert len(inbox(store, "fiona")) == len(inbox(store, "ivan")) == 1


def test_a_step_for_everyone_shows_who_approved_and_who_is_missing(store: Store) -> None:
    publish(store, with_everyone_in_finance())
    call(store, "maya", approve_request, start_purchase(store, 8000).tasks[0].task_id)

    def open_step() -> tuple[str, list[str], list[str]]:
        [step] = call(store, "dana", get_instance, "REQ-0001").current_nodes
        return step.completion, step.approved_by, step.waiting_for

    assert open_step() == ("all", [], ["fiona", "frank"])
    call(store, "fiona", approve_request, task_of(store, "fiona"))
    assert open_step() == ("all", ["fiona"], ["frank"])

    call(store, "frank", reject_request, task_of(store, "frank"), "Too expensive")
    call(store, "dana", resubmit_request, "REQ-0001", {"item": "Oscilloscope", "amount": 6000})
    assert inbox(store, "fiona") == []
    assert open_step() == ("all", ["fiona"], ["frank"])
    final = call(store, "frank", approve_request, task_of(store, "frank")).instance
    assert final.status == "completed"


def test_the_outline_says_when_everyone_has_to_approve(store: Store) -> None:
    call(store, "alice", create_process, with_everyone_in_finance())
    outline = call(store, "alice", get_process, "purchase_approval").draft.outline
    assert '(approver: role "finance", everyone has to approve)' in outline[2]
    assert "everyone" not in outline[0]


def test_a_minimum_holds_at_the_start_and_when_resubmitting(store: Store, path: Path) -> None:
    returned_purchase(store)
    before = dump(path)
    for amount in (0, -5):
        form = {"item": "Oscilloscope", "amount": amount}
        for usecase, target in (
            (start_process_instance, "purchase_approval"),
            (resubmit_request, "REQ-0001"),
        ):
            error = refused(store, "dana", usecase, target, form)
            assert error.code == ErrorCode.INVALID_INPUT and error.details
            [issue] = error.details["issues"]
            assert issue["path"] == "amount" and "0.01" in issue["message"]
    assert dump(path) == before


def test_an_invalid_form_leaves_a_returned_request_as_it_was(store: Store, path: Path) -> None:
    returned_purchase(store)
    before = dump(path)
    form = {"amount": "2900", "color": "red"}
    error = refused(store, "dana", resubmit_request, "REQ-0001", form)
    assert error.code == ErrorCode.INVALID_INPUT and error.details
    assert {issue["path"] for issue in error.details["issues"]} == {"item", "amount", "color"}
    assert dump(path) == before


def test_who_may_resubmit_and_when(store: Store) -> None:
    returned_purchase(store)
    form = {"item": "Oscilloscope", "amount": 2900}
    hidden = refused(store, "evan", resubmit_request, "REQ-0001", form)
    missing = refused(store, "evan", resubmit_request, "REQ-0002", form)
    assert hidden.code == missing.code == ErrorCode.NOT_FOUND
    assert hidden.message == missing.message.replace("REQ-0002", "REQ-0001")
    # The form is wrong too, but correcting it would not help them.
    for user in ("maya", "alice"):
        error = refused(store, user, resubmit_request, "REQ-0001", {})
        assert error.code == ErrorCode.PERMISSION_DENIED

    call(store, "dana", resubmit_request, "REQ-0001", form)
    assert refused(store, "dana", resubmit_request, "REQ-0001", {}).code == ErrorCode.INVALID_STATE


def test_a_request_id_in_place_of_a_task_id_gets_a_hint_from_reject_too(store: Store) -> None:
    returned_purchase(store)
    error = refused(store, "maya", reject_request, "REQ-0001", "No")
    assert error.code == ErrorCode.NOT_FOUND and "list_pending_approvals" in error.message


def test_a_form_is_checked_against_the_version_the_request_started_with(store: Store) -> None:
    returned_purchase(store)
    call(store, "alice", create_draft_from_published, "purchase_approval")
    stricter = purchase()
    stricter["form_fields"][1]["min"] = 5000
    stricter["form_fields"][2]["required"] = True
    call(store, "alice", update_process_draft, "purchase_approval", stricter)
    call(store, "alice", publish_process, "purchase_approval")
    form = {"item": "Oscilloscope", "amount": 2900}
    assert call(store, "dana", resubmit_request, "REQ-0001", form).version_no == 1


def test_a_request_of_a_version_from_before_these_fields_still_works(
    store: Store, path: Path
) -> None:
    publish(store, purchase())
    old = purchase()
    del old["form_fields"][1]["min"]
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE process_versions SET definition = ?", [json.dumps(old)])
    assert "completion" not in json.dumps(old)

    start_purchase(store, 0)
    call(store, "maya", reject_request, task_of(store, "maya"), "Zero?")
    call(store, "dana", resubmit_request, "REQ-0001", {"item": "Oscilloscope", "amount": 8000})
    call(store, "maya", approve_request, task_of(store, "maya"))
    final = call(store, "fiona", approve_request, task_of(store, "fiona")).instance
    assert final.status == "completed"


def test_the_audit_details_of_a_rejection_and_a_resubmission(store: Store) -> None:
    publish(store, purchase())
    form = {"item": "Oscilloscope", "amount": 3000, "justification": "Lab"}
    call(store, "dana", start_process_instance, "purchase_approval", form)
    task_id = task_of(store, "maya")
    rejected = done(store, "maya", reject_request, task_id, " Which model? ")
    after = {"item": "Oscilloscope", "amount": 2900}
    resubmitted = done(store, "dana", resubmit_request, "REQ-0001", after)

    for result in (rejected, resubmitted):
        assert (result.target_type, result.target_id) == ("instance", "REQ-0001")
        assert (result.detail["process_key"], result.detail["version_no"]) == (
            "purchase_approval",
            1,
        )
        assert json.loads(json.dumps(result.detail)) == result.detail
    assert (rejected.detail["task_id"], rejected.detail["comment"]) == (task_id, "Which model?")
    assert [event["type"] for event in rejected.detail["events"]] == [
        "TaskRejected",
        "InstanceReturned",
    ]
    assert resubmitted.detail["changes"] == {
        "amount": {"before": 3000, "after": 2900},
        "justification": {"before": "Lab", "after": None},
    }
    assert [event["type"] for event in resubmitted.detail["events"]] == [
        "InstanceResubmitted",
        "TaskCreated",
    ]


def test_the_schema_teaches_the_minimum_and_the_step_for_everyone(store: Store) -> None:
    view = call(store, "alice", get_definition_schema)
    definitions = view.json_schema["$defs"]
    assert definitions["UserTask"]["properties"]["completion"]["enum"] == ["any", "all"]
    assert "completion" not in definitions["UserTask"]["required"]
    assert "min" in definitions["FormField"]["properties"]
    assert "min" not in definitions["FormField"]["required"]
    example = view.example.model_dump(mode="json")
    assert "all" in [node.get("completion") for node in example["nodes"]]
    assert any(field["min"] for field in example["form_fields"])
