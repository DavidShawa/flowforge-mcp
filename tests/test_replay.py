"""The audit log alone leads to the stored state, and `flowforge verify` finds where it does not."""

import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from random import Random
from typing import Any

import pytest
from databases import dump, environment, execute
from definitions import purchase
from office import Office
from pydantic import TypeAdapter
from test_cli import flowforge

from bench.callers import answer
from bench.company import PROCESSES
from flowforge.core.directory import UserId
from flowforge.core.replay import ReplayFrame, Start
from flowforge.core.state import (
    Approve,
    InstanceId,
    InstanceState,
    Reject,
    Resubmit,
    Task,
    TaskApproved,
    TaskCreated,
    Transfer,
)
from flowforge.examples import load_example
from flowforge.store import (
    History,
    Verdict,
    all_instances,
    frames,
    load_directory,
    load_histories,
    load_instance,
    verify_instances,
)

FIRST = InstanceId("REQ-0001")
OF_FIRST = "WHERE instance_id = 'REQ-0001'"
AT = "WHERE target_id = 'REQ-0001' AND tool ="


def replayed(office: Office, instance_id: InstanceId = FIRST) -> list[ReplayFrame]:
    with office.store.read() as tx:
        history = load_histories(tx, [instance_id])[instance_id]
        assert isinstance(history, History), history
        assert history.form is not None
        return list(frames(load_instance(tx, instance_id), history, load_directory(tx)))


def stored(office: Office, instance_id: InstanceId = FIRST) -> InstanceState:
    with office.store.read() as tx:
        return load_instance(tx, instance_id).state


def verdicts(office: Office) -> dict[str, Verdict]:
    with office.store.read() as tx:
        return {verdict.instance_id: verdict for verdict in verify_instances(tx, all_instances(tx))}


def results(office: Office) -> dict[str, str]:
    return {id_: verdict.result for id_, verdict in verdicts(office).items()}


# --- Any sequence of commands ---

COMMENTS = [None, "  Fine by me. ", "\u200b", 'It\'s 100% "ok"\n\u00e9']


def random_call(rng: Random, office: Office, state: InstanceState, key: str) -> tuple[Any, ...]:
    """A call that someone could make next. A few of them are refused, and those must not count."""
    if state.status == "returned":
        form = rng.choice([PROCESSES[key][1](rng), PROCESSES[key][1](rng), dict(state.form)])
        return state.applicant, "resubmit_request", {"instance_id": state.id, "form": form}
    task = rng.choice([task for task in state.tasks if task.status == "pending"])
    actor = rng.choice(sorted(task.candidates))
    comment = rng.choice(COMMENTS)
    match rng.choices(["approve", "reject", "transfer", "refused"], [5, 3, 3, 1])[0]:
        case "approve":
            return actor, "approve_request", {"task_id": task.id, "comment": comment}
        case "reject":
            return actor, "reject_request", {"task_id": task.id, "comment": " Which project? "}
        case "transfer":
            with office.store.read() as tx:
                receiver = rng.choice(sorted(load_directory(tx).users))
            arguments = {"task_id": task.id, "to_user_id": receiver, "comment": comment}
            return actor, "transfer_task", arguments
        case _:
            return state.applicant, "approve_request", {"task_id": task.id, "comment": None}


@pytest.mark.parametrize("resubmission", ["continue", "reroute"])
def test_after_every_step_of_any_sequence_the_stored_state_is_what_the_log_gives(
    empty_office: Office, resubmission: str
) -> None:
    office = empty_office
    office.publish(purchase(countersigned=True) | {"resubmission": resubmission})
    for key in ("equipment_request", "supplier_onboarding"):
        office.publish(load_example(key) | {"resubmission": resubmission})
    with office.store.read() as tx:
        directory = load_directory(tx)

    done: Counter[str] = Counter()
    resubmitted: Counter[bool] = Counter()  # by whether the request started again
    for seed in range(60):
        rng = Random(seed)
        key = rng.choice(list(PROCESSES))
        applicant = UserId(rng.choice(["dana", "evan", "ines", "olivia"]))
        call: tuple[Any, ...] = (
            applicant, "start_process_instance",
            {"process_key": key, "form": PROCESSES[key][1](rng), "idempotency_key": None},
        )  # fmt: skip
        id_ = InstanceId(f"REQ-{seed + 1:04d}")
        steps = 0
        decided: dict[str, Task] = {}
        for _ in range(15):
            actor, tool, arguments = call
            principal = directory.principal(UserId(actor))
            result = answer(office.store, principal, office.time, tool, arguments)
            done[tool if result.ok else "refused"] += 1
            steps += result.ok
            assert steps, result.error

            now = stored(office, id_)
            tasks = {task.id: task for task in now.tasks}
            assert decided.items() <= tasks.items(), "whoever is too late relies on this"
            decided = {key_: task for key_, task in tasks.items() if task.status != "pending"}
            if tool == "resubmit_request" and result.ok:
                resubmitted[now.path_from_round == now.round] += 1
            replay = replayed(office, id_)
            assert len(replay) == steps, (seed, tool)
            assert replay[-1].after_state == now, (seed, tool)
            assert verdicts(office)[id_] == Verdict(id_, "matched"), (seed, tool)
            if now.status == "completed":
                break
            call = random_call(rng, office, now, key)

    assert set(results(office).values()) == {"matched"}
    assert min(done.values()) >= 10 and len(done) == 6, done
    assert resubmitted[False] >= 10 and (resubmitted[True] >= 10) == (resubmission == "reroute")


def test_a_frame_has_the_command_the_tokens_before_it_and_what_it_led_to(office: Office) -> None:
    office.buy()
    office.reject("maya", "Which project?")
    office.resubmit(9000)
    office.transfer("maya", "marcus", comment="I am away")
    office.approve("marcus", comment="Fine")

    start, reject, resubmit, transfer, approve = replayed(office)
    assert start.command == Start(UserId("dana"), {"item": "Oscilloscope", "amount": 8000})
    assert start.before_tokens == ()
    assert isinstance(reject.command, Reject) and reject.command.comment == "Which project?"
    assert isinstance(resubmit.command, Resubmit) and resubmit.command.form["amount"] == 9000
    assert isinstance(transfer.command, Transfer) and transfer.command.receiver == "marcus"
    assert isinstance(approve.command, Approve) and approve.command.actor == "marcus"
    assert [token.node_id for token in approve.before_tokens] == ["manager_approval"]
    assert [token.node_id for token in approve.after_state.tokens] == ["finance_review"]
    assert isinstance(approve.events[0], TaskApproved)
    assert isinstance(approve.events[-1], TaskCreated)


def test_a_frame_can_be_sent_as_json(office: Office) -> None:
    office.buy()
    office.approve("maya")
    sent = json.loads(TypeAdapter(list[ReplayFrame]).dump_json(replayed(office)))
    assert sent[1]["before_tokens"][0]["node_id"] == "manager_approval"
    assert sent[1]["after_state"]["tasks"][0]["candidates"] == ["maya"]


# --- What does not agree ---


@pytest.fixture
def three(office: Office) -> Office:
    """REQ-0001 has been through every command. The two others wait for maya."""
    office.buy()
    office.reject("maya", "Which project?")
    office.resubmit()
    office.transfer("maya", "marcus")
    office.approve("marcus", comment="Fine")
    office.buy()
    office.buy()
    assert set(results(office).values()) == {"matched"}
    return office


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ("UPDATE tasks SET status = 'pending' WHERE id = 'REQ-0001-T3'", "status of REQ-0001-T3"),
        ("UPDATE tasks SET comment = 'No' WHERE id = 'REQ-0001-T3'", "comment of REQ-0001-T3"),
        ("DELETE FROM task_handovers", "handovers of REQ-0001-T3"),
        ("UPDATE tokens SET node_id = 'done' WHERE instance_id = 'REQ-0001'", "tokens"),
        ("UPDATE instances SET status = 'completed' WHERE id = 'REQ-0001'", "status"),
        ("UPDATE instances SET applicant_id = 'evan' WHERE id = 'REQ-0001'", "stored as ('evan'"),
        (
            "UPDATE instances SET form = json_set(form, '$.amount', 1) WHERE id = 'REQ-0001'",
            "form",
        ),
        (f"DELETE FROM audit_log {AT} 'reject_request'", "the engine refuses command 1"),
        (f"DELETE FROM audit_log {AT} 'approve_request'", "tokens"),
        (
            "UPDATE audit_log SET detail = json_set(detail, '$.events[1].target', 'done') "
            f"{AT} 'approve_request'",
            "the replay of command 4 gives other events",
        ),
    ],
)
def test_one_change_to_one_request_is_one_mismatch(three: Office, change: str, named: str) -> None:
    execute(three.path, change)
    found = verdicts(three)
    assert results(three) == {
        "REQ-0001": "mismatched", "REQ-0002": "matched", "REQ-0003": "matched",
    }  # fmt: skip
    assert any(named in reason for reason in found["REQ-0001"].reasons)


@pytest.fixture
def told_twice(empty_office: Office) -> Office:
    """REQ-0001 started again, so its first step has notified dana twice."""
    definition = purchase() | {"resubmission": "reroute"}
    first = {"type": "sendTask", "id": "receipt", "name": "Receipt"}
    definition["nodes"].append(first | {"recipients": {"kind": "applicant"}})
    [begin] = [flow for flow in definition["flows"] if flow["id"] == "to_manager"]
    definition["flows"].append({"id": "told", "source": "receipt", "target": begin["target"]})
    begin["target"] = "receipt"
    office = empty_office
    office.publish(definition)
    office.buy()
    office.approve("maya")
    office.reject("frank", "Too much")
    office.resubmit(3000)
    office.approve("maya")
    office.buy()
    assert results(office) == {"REQ-0001": "matched", "REQ-0002": "matched"}
    return office


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (
            f"DELETE FROM notifications {OF_FIRST}",
            "notified by receipt is [], and the replay gives ['dana', 'dana']",
        ),
        (
            f"UPDATE notifications SET recipient_id = 'evan' {OF_FIRST} AND node_id = 'receipt'",
            "notified by receipt is ['evan', 'evan'], and the replay gives",
        ),
        (
            "DELETE FROM notifications WHERE id = (SELECT min(id) FROM notifications)",
            "notified by receipt is ['dana'], and the replay gives ['dana', 'dana']",
        ),
        (
            "INSERT INTO notifications (instance_id, node_id, recipient_id) "
            "VALUES ('REQ-0001', 'finance_review', 'frank')",
            "notified by finance_review is ['frank'], and the replay gives []",
        ),
    ],
)
def test_a_changed_notification_is_a_mismatch_that_says_who_was_notified(
    told_twice: Office, change: str, named: str
) -> None:
    execute(told_twice.path, change)
    found = verdicts(told_twice)
    assert results(told_twice) == {"REQ-0001": "mismatched", "REQ-0002": "matched"}
    assert named in "; ".join(found["REQ-0001"].reasons)


def test_true_and_1_are_different_values_of_a_form(empty_office: Office) -> None:
    empty_office.publish(load_example("supplier_onboarding"))
    form = PROCESSES["supplier_onboarding"][1](Random(1)) | {"handles_personal_data": True}
    empty_office.ok("dana", "start_process_instance", process_key="supplier_onboarding", form=form)
    assert results(empty_office) == {FIRST: "matched"}
    path = "$.handles_personal_data"
    execute(empty_office.path, f"UPDATE instances SET form = json_set(form, '{path}', 1)")
    assert results(empty_office) == {FIRST: "mismatched"}


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (f"DELETE FROM audit_log {AT} 'start_process_instance'", "does not begin with its start"),
        (
            f"UPDATE audit_log SET detail = json_set(detail, '$.mood', 1) {AT} 'approve_request'",
            "cannot read a row",
        ),
        (
            f"UPDATE audit_log SET detail = json_remove(detail, '$.events') {AT} 'reject_request'",
            "cannot read a row",
        ),
        (f"UPDATE audit_log SET detail = NULL {AT} 'transfer_task'", "cannot read a row"),
        (f"UPDATE audit_log SET tool = 'escalate' {AT} 'approve_request'", "cannot read a row"),
        (
            f"UPDATE audit_log SET detail = json_set(detail, '$.form', 7) "
            f"{AT} 'start_process_instance'",
            "cannot read a row",
        ),
    ],
)
def test_a_log_that_cannot_be_read_is_unverifiable_and_not_a_mismatch(
    three: Office, change: str, reason: str
) -> None:
    execute(three.path, change)
    found = verdicts(three)
    assert found["REQ-0001"].result == "unverifiable"
    assert reason in found["REQ-0001"].reasons[0]
    assert found["REQ-0002"].result == found["REQ-0003"].result == "matched"


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE departments SET manager_id = 'marcus' WHERE manager_id = 'maya'",
        "UPDATE departments SET manager_id = 'dana' WHERE manager_id = 'maya'",  # nobody is left
        "UPDATE users SET roles = '[\"employee\"]' WHERE id = 'frank'",
    ],
)
@pytest.mark.parametrize("countersigned", [False, True])
def test_a_request_from_before_a_change_of_the_company_is_unverifiable(
    empty_office: Office, change: str, countersigned: bool
) -> None:
    empty_office.publish(purchase(countersigned=countersigned))
    empty_office.buy()
    empty_office.approve("maya")
    execute(empty_office.path, change)
    verdict = verdicts(empty_office)[FIRST]
    assert (verdict.result, verdict.reasons[0][:11]) == ("unverifiable", "the company")


def test_a_start_from_before_the_form_was_logged_uses_the_next_best_source(three: Office) -> None:
    execute(three.path, "UPDATE audit_log SET detail = json_remove(detail, '$.form')")
    found = verdicts(three)
    assert {verdict.result for verdict in found.values()} == {"matched"}
    # The resubmission of the first one logged the form that it replaced.
    assert [verdict.form_from_log for verdict in found.values()] == [True, False, False]


def test_a_repeated_start_and_a_look_up_are_no_commands(office: Office) -> None:
    form = {"item": "Oscilloscope", "amount": 8000}
    for _ in range(2):
        office.ok(
            "dana", "start_process_instance",
            process_key="purchase_approval", form=form, idempotency_key="k1",
        )  # fmt: skip
    office.show("dana")
    office.ok("dana", "remind_approvers", instance_id=FIRST)
    assert len(replayed(office)) == 1
    assert results(office) == {FIRST: "matched"}


# --- The command ---


def test_verify_counts_and_names_what_does_not_match_and_writes_nothing(
    three: Office, tmp_path: Path
) -> None:
    env = environment(three.path)
    before = dump(three.path)
    good = flowforge(tmp_path, "verify", **env)
    assert good.returncode == 0, good.stderr
    assert "Replayed 3 of 3 requests" in good.stdout
    assert "matched:      3\nmismatched:   0\nunverifiable: 0\n" in good.stdout
    assert "requests per second" in good.stdout
    assert dump(three.path) == before

    execute(three.path, "UPDATE tasks SET status = 'approved' WHERE id = 'REQ-0002-T2'")
    bad = flowforge(tmp_path, "verify", **env)
    assert bad.returncode == 1
    assert "matched:      2\nmismatched:   1\n  REQ-0002: status of REQ-0002-T2 is" in bad.stdout

    some = flowforge(tmp_path, "verify", "--sample", "2", **env)
    assert "Replayed 2 of 3 requests" in some.stdout


@pytest.mark.sqlite(reason="no older version wrote to PostgreSQL")
@pytest.mark.parametrize(
    "missing",
    [["outbox"], ["outbox", "instance_routes"], ["outbox", "instance_routes", "task_handovers"]],
    ids=len,
)
def test_verify_reads_a_file_from_before_a_table_was_added_and_leaves_it_alone(
    office: Office, tmp_path: Path, missing: list[str]
) -> None:
    """A file that lacks a table has nothing to tell in it: no request was handed over there."""
    office.buy()
    office.reject("maya", "Which model?")
    office.resubmit(9000)
    old = tmp_path / "backup" / "old.db"
    old.parent.mkdir()
    with closing(sqlite3.connect(office.path)) as conn:
        conn.execute("VACUUM INTO ?", [str(old)])
    execute(old, *(f"DROP TABLE {table}" for table in missing))
    before = old.read_bytes()

    result = flowforge(tmp_path, "verify", FLOWFORGE_DB=str(old))
    assert result.returncode == 0, result.stderr
    assert "matched:      1\nmismatched:   0\nunverifiable: 0\n" in result.stdout
    assert old.read_bytes() == before


def test_verify_refuses_a_database_that_lacks_what_every_version_had(tmp_path: Path) -> None:
    execute(tmp_path / "flowforge.db", "CREATE TABLE notes (text)")
    result = flowforge(tmp_path, "verify")
    assert result.returncode == 1 and "no such table: instances" in result.stderr
    assert "Traceback" not in result.stderr


def test_verify_refuses_a_file_that_is_missing_or_no_database(tmp_path: Path) -> None:
    missing = flowforge(tmp_path, "verify")
    assert missing.returncode == 1 and "there is no file flowforge.db" in missing.stderr
    assert not (tmp_path / "flowforge.db").exists()

    (tmp_path / "flowforge.db").write_text("not a database, but long enough to be read as one")
    other = flowforge(tmp_path, "verify")
    assert other.returncode == 1 and "cannot be verified" in other.stderr
    assert "Traceback" not in other.stderr

    none = flowforge(tmp_path, "verify", "--sample", "0")
    assert none.returncode == 2 and "not a whole number above 0" in none.stderr


def test_verify_can_read_a_path_with_characters_that_a_uri_reserves(tmp_path: Path) -> None:
    office = Office(tmp_path / "50% off? #1" / "demo.db")
    office.publish(purchase())
    office.buy()
    result = flowforge(tmp_path, "verify", FLOWFORGE_DB=str(office.path))
    assert result.returncode == 0, result.stderr
    assert "matched:      1" in result.stdout
