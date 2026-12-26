"""What the page reads to show the inside of the engine: the steps of a request, and the checks of a
version with the paths that they walked."""

import json
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any, get_args

import pytest
from databases import dump, execute
from definitions import PURCHASE, purchase
from fastapi.testclient import TestClient
from office import Office
from test_exploration import chain
from test_query_plans import statements
from test_web import equipment

from flowforge import web
from flowforge.audit_detail import EVENTS
from flowforge.core import engine
from flowforge.core.validation import MAX_REPORTED_RUNS, Level, LevelName, Run
from flowforge.examples import load_example
from flowforge.web import create_app, fitting, steps

EQUIPMENT = "equipment_request"


@pytest.fixture
def site(empty_office: Office) -> Iterator[TestClient]:
    app = create_app(empty_office.store, stopping=lambda: False)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client


def replay(site: TestClient, instance_id: str = "REQ-0001") -> Any:
    answer = site.get(f"/api/requests/{instance_id}/steps")
    assert answer.status_code == 200, answer.text
    return answer.json()


def paths(site: TestClient, key: str, version_no: int = 1) -> Any:
    answer = site.get(f"/api/processes/{key}/versions/{version_no}/paths")
    assert answer.status_code == 200, answer.text
    return answer.json()


def at(tokens: list[dict[str, str]]) -> list[str]:
    return [token["node_id"] for token in tokens]


def kinds(step: Any) -> list[str]:
    return [event["type"] for event in step["events"]]


# --- The steps of a request ---


def test_every_step_has_its_command_where_the_request_was_and_what_happened(
    office: Office, site: TestClient
) -> None:
    office.buy()
    office.approve("maya", comment="For the lab")
    office.transfer("fiona", "ines", comment="You know them")

    shown = replay(site)
    assert (shown["result"], shown["reasons"], shown["form_from_log"]) == ("matched", [], True)
    assert shown["total_steps"] == 3
    started, approved, transferred = shown["steps"]
    assert started["command"]["kind"] == "start"
    assert (started["before"], at(started["after"]["tokens"])) == ([], ["manager_approval"])

    command = approved["command"]
    assert (command["kind"], command["actor_id"]) == ("approve", "maya")
    assert (command["node_id"], command["comment"]) == ("manager_approval", "For the lab")
    assert command["at"] > started["command"]["at"]
    assert approved["before"] == started["after"]["tokens"]
    assert kinds(approved) == ["TaskApproved", "FlowTaken", "FlowTaken", "TaskCreated"]
    assert at(approved["after"]["tokens"]) == ["finance_review"]
    assert approved["after"]["taken"] == ["to_manager", "to_check", "to_finance"]

    command = transferred["command"]
    assert (command["kind"], command["receiver"]) == ("transfer", "ines")
    assert transferred["before"] == transferred["after"]["tokens"]


def test_the_last_step_stands_as_the_request_does_now(office: Office, site: TestClient) -> None:
    office.buy()
    office.approve("maya")
    office.approve("frank")
    now = site.get("/api/requests/REQ-0001").json()
    after = replay(site)["steps"][-1]["after"]
    shared = after.keys() & now.keys()
    assert shared >= {"status", "round", "path_from_round", "form", "steps", "taken", "notified"}
    assert {name: after[name] for name in shared} == {name: now[name] for name in shared}


def test_a_branch_that_arrives_first_waits_at_the_join(
    empty_office: Office, site: TestClient
) -> None:
    equipment(empty_office)
    empty_office.approve("ines")
    empty_office.approve("frank")
    forked, waiting, joined = replay(site)["steps"]
    assert sorted(at(forked["after"]["tokens"])) == ["finance_review", "it_review"]
    assert len({token["id"] for token in forked["after"]["tokens"]}) == 2
    assert sorted(at(waiting["after"]["tokens"])) == ["finance_review", "merge"]
    [merge] = [step for step in waiting["after"]["steps"] if step["node_id"] == "merge"]
    assert merge["status"] == "joining"
    assert "TokensJoined" in kinds(joined) and "TokensJoined" not in kinds(waiting)
    assert (joined["after"]["tokens"], joined["after"]["status"]) == ([], "completed")


def test_a_request_that_was_rejected_several_times_shows_every_round(
    office: Office, site: TestClient
) -> None:
    office.buy()
    for amount in (7000, 6000, 5500):
        office.reject("maya", "Still too much")
        office.resubmit(amount)
    shown = replay(site)
    assert shown["result"] == "matched"
    assert [step["command"]["kind"] for step in shown["steps"]] == [
        "start",
        *["reject", "resubmit"] * 3,
    ]
    assert [step["no"] for step in shown["steps"]] == [1, 2, 3, 4, 5, 6, 7]
    assert [step["after"]["round"] for step in shown["steps"]] == [1, 1, 2, 2, 3, 3, 4]
    last = shown["steps"][-1]
    assert last["command"]["changes"] == {"amount": {"before": 6000, "after": 5500}}
    assert last["after"]["form"]["amount"] == 5500
    assert {step["after"]["path_from_round"] for step in shown["steps"]} == {1}


def test_a_request_that_started_again_shows_its_old_and_its_new_path(
    empty_office: Office, site: TestClient
) -> None:
    office = empty_office
    office.publish(purchase() | {"resubmission": "reroute"})
    office.buy()
    office.approve("maya")
    office.reject("frank", "Too much")
    office.resubmit(600)
    office.approve("maya")
    shown = replay(site)
    assert shown["result"] == "matched"
    *earlier, again, done = shown["steps"]
    assert all(step["after"]["taken_before"] == [] for step in earlier)
    assert kinds(again)[:2] == ["InstanceResubmitted", "InstanceRerouted"]
    old = ["to_manager", "to_check", "to_finance"]
    assert (again["after"]["taken_before"], again["after"]["taken"]) == (old, ["to_manager"])
    assert at(again["before"]) == ["finance_review"]
    assert at(again["after"]["tokens"]) == ["manager_approval"]
    assert done["after"]["taken_before"] == old
    assert done["after"]["taken"] == ["to_manager", "to_check", "to_notify", "to_done"]


def test_a_stored_state_that_was_changed_by_hand_is_a_mismatch(
    office: Office, site: TestClient
) -> None:
    office.buy()
    office.approve("maya")
    execute(office.path, "UPDATE tasks SET status = 'pending' WHERE id = 'REQ-0001-T2'")
    shown = replay(site)
    assert (shown["result"], shown["cause"]) == ("mismatched", None)
    assert "status of REQ-0001-T2" in shown["reasons"][0]
    assert len(shown["steps"]) == 2


def test_the_steps_and_the_verdict_come_from_one_load_and_one_replay(
    office: Office, site: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    office.buy()
    office.approve("maya")
    started = 0

    def start(*arguments: Any) -> engine.Step:
        nonlocal started
        started += 1
        return begin(*arguments)

    begin = engine.start
    monkeypatch.setattr(engine, "start", start)
    with statements() as seen:
        assert len(replay(site)["steps"]) == 2
    texts = [sql for sql, _ in seen if sql.startswith("SELECT")]
    assert texts and len(set(texts)) == len(texts)
    assert started == 1


def test_steps_go_on_after_one_whose_events_are_not_those_of_the_log(
    office: Office, site: TestClient
) -> None:
    office.buy()
    office.approve("maya")
    office.approve("frank")
    changed = "json_set(detail, '$.events[1].target', 'done')"
    where = "id = (SELECT min(id) FROM audit_log WHERE tool = 'approve_request')"
    execute(office.path, f"UPDATE audit_log SET detail = {changed} WHERE {where}")
    shown = replay(site)
    assert (shown["result"], len(shown["steps"])) == ("mismatched", 3)
    assert shown["reasons"] == ["the replay of command 1 gives other events than the log has"]


def test_a_forged_notification_is_a_mismatch(office: Office, site: TestClient) -> None:
    office.buy(3000)
    office.approve("maya")
    execute(office.path, "UPDATE notifications SET recipient_id = 'dana'")
    assert site.get("/api/requests/REQ-0001").json()["notified"] == {"notify_office": ["dana"]}
    shown = replay(site)
    assert shown["result"] == "mismatched"
    assert "notified by notify_office is ['dana'], and the replay gives" in shown["reasons"][0]


def test_steps_end_at_a_command_that_the_engine_refuses(office: Office, site: TestClient) -> None:
    office.buy()
    office.reject("maya", "Which one?")
    office.resubmit()
    execute(office.path, "DELETE FROM audit_log WHERE tool = 'reject_request'")
    shown = replay(site)
    assert shown["result"] == "mismatched"
    assert (shown["total_steps"], len(shown["steps"])) == (2, 1)


def test_a_log_that_cannot_be_read_has_no_steps_and_says_why(
    office: Office, site: TestClient
) -> None:
    office.buy()
    execute(office.path, "DELETE FROM audit_log WHERE tool = 'start_process_instance'")
    shown = replay(site)
    assert (shown["result"], shown["cause"]) == ("unverifiable", "no_start")
    assert (shown["total_steps"], shown["steps"]) == (0, [])


def test_only_the_newest_steps_are_in_a_long_answer(
    office: Office, site: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    office.buy()
    for giver, receiver in [("maya", "ines"), ("ines", "ivan"), ("ivan", "maya")]:
        office.transfer(giver, receiver)
    every = replay(site)["steps"]
    monkeypatch.setattr(steps, "MAX_STEPS", 3)
    shown = replay(site)
    assert (shown["total_steps"], shown["steps"]) == (4, every[1:])

    monkeypatch.setattr(fitting, "MAX_ANSWER_BYTES", 1)
    assert replay(site)["steps"] == every[-1:]
    monkeypatch.setattr(
        fitting, "MAX_ANSWER_BYTES", sum(len(json.dumps(step)) for step in every[2:])
    )
    assert replay(site)["steps"] == every[2:]


@pytest.mark.parametrize("instance_id", ["REQ-0009", "nothing", "%27"])
def test_an_unknown_request_is_not_found(
    office: Office, site: TestClient, instance_id: str
) -> None:
    office.buy()
    answer = site.get(f"/api/requests/{instance_id}/steps")
    assert answer.status_code == 404 and "No request" in answer.json()["detail"]


# --- The checks of a version ---


def starving() -> dict[str, Any]:
    """Cheap equipment leaves the branch of finance before the join, which then waits for ever."""
    definition = load_example(EQUIPMENT)
    [reviewed] = [flow for flow in definition["flows"] if flow["source"] == "finance_review"]
    reviewed["target"] = "cost_check"
    definition["nodes"].append(
        {
            "type": "exclusiveGateway",
            "id": "cost_check",
            "name": "Cost check",
            "default_flow": "cheap",
        }
    )
    condition = {"field": "estimated_cost", "op": "gte", "value": 200}
    definition["flows"] += [
        {"id": "costly", "source": "cost_check", "target": "merge", "condition": condition},
        {"id": "cheap", "source": "cost_check", "target": "done"},
    ]
    return definition


def test_a_draft_with_a_starving_join_shows_the_path_on_which_it_starves(
    empty_office: Office, site: TestClient
) -> None:
    empty_office.ok("alice", "create_process", definition=starving())
    report = paths(site, EQUIPMENT)
    assert [(level["name"], level["outcome"]) for level in report["levels"]] == [
        ("references", "passed"),
        ("graph", "passed"),
        ("pairing", "failed"),
        ("conditions_and_people", "passed"),
    ]
    assert [issue["code"] for issue in report["levels"][2]["issues"]] == ["PARALLEL_JOIN_STARVED"]
    sound, stuck = report["runs"]
    assert stuck["choices"] == [{"gateway": "cost_check", "flow": "cheap"}]
    assert (stuck["outcome"], stuck["waiting_at"]) == ("starved", ["merge"])
    assert "cheap" in stuck["route"] and "costly" not in stuck["route"]
    assert (sound["outcome"], sound["waiting_at"]) == ("completed", [])
    assert report["all_explored"] and 0 < report["moves_used"] < report["max_moves"]


def test_a_published_version_is_checked_too(office: Office, site: TestClient) -> None:
    report = paths(site, PURCHASE)
    assert {level["outcome"] for level in report["levels"]} == {"passed"}
    assert [run["route"] for run in report["runs"]] == [
        ["to_manager", "to_check", "to_finance", "finance_to_notify", "to_done"],
        ["to_manager", "to_check", "to_notify", "to_done"],
    ]


def test_no_path_is_walked_when_the_shape_is_wrong(empty_office: Office, site: TestClient) -> None:
    definition = purchase()
    definition["flows"].pop()
    empty_office.ok("alice", "create_process", definition=definition)
    report = paths(site, PURCHASE)
    assert [level["outcome"] for level in report["levels"]] == [
        "passed",
        "failed",
        "skipped",
        "passed",
    ]
    assert report["runs"] == []


def test_a_defect_is_shown_when_not_all_paths_fit(
    empty_office: Office, site: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    another = starving() | {"name": "Equipment for the lab"}  # the page keeps answers in memory
    empty_office.ok("alice", "create_process", definition=another)
    monkeypatch.setattr(fitting, "MAX_ANSWER_BYTES", 1)
    report = paths(site, EQUIPMENT)
    assert [run["outcome"] for run in report["runs"]] == ["starved"]
    assert report["runs_explored"] == 2


def test_the_paths_of_a_large_process_make_an_answer_of_limited_size(
    empty_office: Office, site: TestClient
) -> None:
    empty_office.ok("alice", "create_process", definition=chain(20, forks=False))
    answer = site.get(f"/api/processes/{chain(20, forks=False)['key']}/versions/1/paths")
    report = answer.json()
    assert report["runs_explored"] == MAX_REPORTED_RUNS and not report["all_explored"]
    assert 0 < len(report["runs"]) <= MAX_REPORTED_RUNS
    assert len(answer.content) < fitting.MAX_ANSWER_BYTES + 5_000


@pytest.mark.parametrize(
    ("address", "status"),
    [
        (f"{PURCHASE}/versions/2", 404),
        ("nothing/versions/1", 404),
        (f"{PURCHASE}/versions/0", 422),
        (f"{PURCHASE}/versions/latest", 422),
        (f"{PURCHASE}/versions/{10**30}", 422),
    ],
)
def test_a_version_that_does_not_exist_is_refused(
    office: Office, site: TestClient, address: str, status: int
) -> None:
    assert site.get(f"/api/processes/{address}/paths").status_code == status


def test_reading_them_writes_nothing_and_no_audit_row(office: Office, site: TestClient) -> None:
    office.buy()
    before = dump(office.path)
    replay(site)
    paths(site, PURCHASE)
    assert dump(office.path) == before


def test_everything_that_the_answers_name_has_words_in_both_languages() -> None:
    words = (Path(web.__file__).parent / "static/words.js").read_text("utf-8")
    events = EVENTS.keys() - {"FlowTaken"}  # its words depend on the step that it leaves
    names = [*events, *steps.CAUSES.values(), *get_args(LevelName)]
    names += get_args(steps.Command.model_fields["kind"].annotation)
    names += get_args(steps.Replay.model_fields["result"].annotation)
    names += get_args(Run.model_fields["outcome"].annotation)
    names += get_args(Level.model_fields["outcome"].annotation)
    assert [name for name in names if len(re.findall(rf"\b{name}: ", words)) < 2] == []


# --- What the page makes of it ---

STATIC = Path(web.__file__).parent / "static"


@pytest.mark.skipif(shutil.which("node") is None, reason="runs the script of the page in Node.js")
def test_a_place_in_the_address_that_is_no_whole_number_in_range_is_none(tmp_path: Path) -> None:
    (tmp_path / "place.mjs").write_text((STATIC / "place.js").read_text("utf-8"), "utf-8")
    code = """
        import { filled, placeIn } from "./place.mjs";
        const texts = ["1.5", "0", "-1", "4", "x", "", undefined, "NaN", "Infinity", "2", "3"];
        const places = texts.map((text) => placeIn(Number(text), 2, 3));
        const bars = [0, 50_000, 100_000, 100_185].map((used) => filled(used, 100_000));
        console.log(JSON.stringify([places, bars]));
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", code], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    places, bars = json.loads(result.stdout)
    assert places == [None] * 9 + [2, 3]
    assert bars == [0, 50, 100, 100]
