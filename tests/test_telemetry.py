"""What the page shows about the load, and the reports that it compares."""

import json
import re
from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any

import anyio
import pytest
from databases import Location, execute
from fastapi.testclient import TestClient
from mcp import Client
from office import Office
from test_stages import BusyOnce

from flowforge import web
from flowforge.__main__ import find_principal
from flowforge.calls import App
from flowforge.core.directory import UserId
from flowforge.policy import POLICY
from flowforge.server import build_server
from flowforge.store import AuditEntry, CallStats, Store, Tx, insert_audit, insert_call_stats
from flowforge.web import runs, telemetry
from flowforge.web.fitting import MAX_ANSWER_BYTES
from flowforge.web.telemetry import LoadMeter, Telemetry

STATIC = Path(web.__file__).parent / "static"
only_postgres = pytest.mark.postgres(reason="SQLite has one writer, so ids commit in their order")
NOON = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class Desk:
    """Calls at chosen times, and a clock for the meter that reads them."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.time = NOON
        self.meter = LoadMeter(store, now=lambda: self.time)

    def call(
        self, seconds_after_noon: float, *ms: float, tool: str = "get_instance", **more: Any
    ) -> None:
        with self.store.write() as tx:
            for one in ms:
                self.insert(tx, seconds_after_noon, one, tool, **more)

    def insert(
        self, tx: Tx, seconds_after_noon: float, ms: float, tool: str = "get_instance", **more: Any
    ) -> None:
        at = NOON + timedelta(seconds=seconds_after_noon)
        outcome = "failed" if more.get("error_code") else "ok"
        entry = AuditEntry(at, UserId("dana"), tool, None, None, outcome, **more)
        stages = [
            {"name": "confirmation", "conclusion": "client_agreed", "ms": 60_000.0},
            {"name": "execution", "conclusion": "read", "ms": ms},
        ]
        id_ = insert_audit(tx, entry)
        insert_call_stats(tx, id_, CallStats(stages, None, "http", None, 1))

    def read(self, seconds_after_noon: float) -> Telemetry:
        self.time = NOON + timedelta(seconds=seconds_after_noon)
        return self.meter.read()


@pytest.fixture
def desk(store: Store) -> Desk:
    return Desk(store)


@pytest.fixture
def site(office: Office) -> Iterator[TestClient]:
    app = web.create_app(office.store, stopping=lambda: True)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client


def test_an_empty_log_has_a_minute_without_calls(desk: Desk, path: Location) -> None:
    seen = desk.read(0)
    name = r"SQLite \d+\.\d+\.\d+" if isinstance(path, Path) else r"PostgreSQL \d+\.\d+.*"
    assert re.fullmatch(name, seen.database)
    assert (seen.requests, seen.audit_rows, seen.calls) == (0, 0, 0)
    assert (seen.calls_of_each_second, seen.calls_per_second) == ([0] * 60, 0)
    assert (seen.invalid_state, seen.busy, seen.tools) == (0, 0, [])


def test_the_minute_slides_and_has_whole_seconds_only(desk: Desk) -> None:
    desk.call(0.2, 1, 1)
    desk.call(3.9, 1)
    assert desk.read(3.95).calls_of_each_second[-3:] == [2, 0, 0]
    seen = desk.read(4)
    assert seen.calls_of_each_second[-4:] == [2, 0, 0, 1]
    assert (seen.calls, seen.calls_per_second) == (3, 0.6)
    assert desk.read(60).calls == 3
    assert desk.read(61).calls == 1
    seen = desk.read(64)
    assert (seen.calls, seen.tools, seen.audit_rows) == (0, [], 3)


def test_a_call_is_counted_once_however_often_the_page_asks(desk: Desk) -> None:
    for second in range(5):
        desk.call(second + 0.5, 1)
        for _ in range(3):
            desk.read(second + 1)
    assert desk.read(5).calls_of_each_second[-6:] == [0, 1, 1, 1, 1, 1]


def test_the_latency_of_a_tool_leaves_out_the_wait_for_a_person(desk: Desk) -> None:
    desk.call(0, *range(1, 101))
    desk.call(0, 7, 5, tool="approve_request")
    approve, get = desk.read(1).tools
    assert (approve.tool, approve.calls, approve.median_ms, approve.p99_ms) == (
        "approve_request", 2, 6, 7,
    )  # fmt: skip
    assert (get.tool, get.calls, get.median_ms, get.p99_ms) == ("get_instance", 100, 50.5, 99)


def test_calls_that_came_too_late_are_told_from_those_that_found_the_database_busy(
    office: Office,
) -> None:
    office.buy()
    task_id = office.task("maya")
    office.approve("maya")
    office.refused("maya", "approve_request", "INVALID_STATE", task_id=task_id)
    dana = find_principal(office.store, UserId("dana"))
    server = build_server(App(BusyOnce(office.path, "write"), dana, lambda: office.time))

    async def look() -> None:
        async with Client(server) as client:
            await client.call_tool("get_instance", {"instance_id": "REQ-0001"})

    anyio.run(look)
    seen = LoadMeter(office.store, now=lambda: office.time + timedelta(seconds=1)).read()
    assert (seen.invalid_state, seen.busy) == (1, 1)


def test_a_row_that_was_written_late_still_counts_for_its_second(desk: Desk) -> None:
    desk.call(0, 1)
    desk.call(8, 1)
    desk.read(9)
    desk.call(1, 1, error_code="BUSY")
    seen = desk.read(10)
    assert (seen.calls, seen.busy, seen.calls_of_each_second[-9]) == (3, 1, 1)


@only_postgres
@pytest.mark.parametrize("looked_before", [False, True])
def test_a_call_that_commits_after_a_later_one_still_counts(
    desk: Desk, looked_before: bool
) -> None:
    desk.call(0, 1)
    if looked_before:
        desk.read(1)
    with desk.store.write() as slow:
        desk.insert(slow, 1, 7, "approve_request")
        desk.call(1.1, 1)
        assert desk.read(2).calls_of_each_second[-2:] == [1, 1]
        desk.call(2, 1)
        assert desk.read(3).calls_of_each_second[-3:] == [1, 1, 1]
    seen = desk.read(4)
    assert seen.calls_of_each_second[-4:] == [1, 2, 1, 0]
    assert [(tool.tool, tool.median_ms) for tool in seen.tools] == [
        ("approve_request", 7), ("get_instance", 1),
    ]  # fmt: skip
    assert desk.read(5).calls == 4, "it counts once"


@only_postgres
def test_a_minute_in_which_the_ids_jump_can_still_be_read(desk: Desk, path: Location) -> None:
    """As after a copy, or when very many calls are rolled back."""
    seconds = 65_535 // telemetry.MAX_NEW_CALLS + 2
    for second in range(seconds):
        desk.call(second, 1)
        execute(
            path, "SELECT setval('audit_log_id_seq', nextval('audit_log_id_seq') + 6000)"
        )  # fmt: skip
        desk.read(second + 1)
    with desk.store.write() as slow:
        desk.insert(slow, seconds, 1)
        desk.call(seconds, 1)
        assert desk.read(seconds + 1).calls == seconds + 1
    assert desk.read(seconds + 2).calls == seconds + 2, "a late call still counts"


@only_postgres
def test_a_call_that_was_rolled_back_makes_the_number_of_rows_a_limit(desk: Desk) -> None:
    desk.call(0, 1)
    with suppress(InterruptedError), desk.store.write() as tx:
        desk.insert(tx, 0, 1)
        raise InterruptedError
    desk.call(0, 1)
    seen = desk.read(1)
    assert (seen.calls, seen.audit_rows, seen.audit_rows_are_exact) == (2, 3, False)


@pytest.mark.sqlite(reason="PostgreSQL uses up the numbers, see the test above")
def test_a_call_that_was_rolled_back_leaves_the_number_of_rows_exact(desk: Desk) -> None:
    desk.call(0, 1)
    with suppress(InterruptedError), desk.store.write() as tx:
        desk.insert(tx, 0, 1)
        raise InterruptedError
    desk.call(0, 1)
    seen = desk.read(1)
    assert (seen.calls, seen.audit_rows, seen.audit_rows_are_exact) == (2, 2, True)


def test_older_rows_without_stages_count_as_calls_without_a_latency(
    desk: Desk, path: Location
) -> None:
    desk.call(0, 1)
    execute(path, "DELETE FROM audit_log_stats")
    seen = desk.read(1)
    assert (seen.calls, seen.tools) == (1, [])


def test_seconds_that_were_not_read_are_not_shown_as_quiet(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telemetry, "MAX_NEW_CALLS", 4)
    desk.call(0, 1, 1)
    desk.call(1, 1, 1)
    desk.call(2, 1, 1, 1)
    seen = desk.read(3)
    assert seen.calls_of_each_second == [None] * 59 + [3]  # the one before was read in part
    assert (seen.calls, seen.calls_per_second) == (3, 3)
    desk.call(3, 1)
    assert desk.read(4).calls_of_each_second == [None] * 58 + [3, 1]


def test_after_a_reset_the_minute_starts_again(desk: Desk) -> None:
    desk.call(0, 1, 1, 1)
    assert desk.read(1).calls == 3
    desk.store.reset()
    assert desk.read(2).calls == 0
    desk.call(2, 1, 1, 1, 1)
    assert desk.read(3).calls == 4


def test_the_answer_is_small_with_every_tool(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    for tool in POLICY:
        desk.call(0, 1, tool=tool)
    seen = desk.read(1)
    assert [tool.tool for tool in seen.tools] == sorted(POLICY)
    assert len(seen.model_dump_json()) < MAX_ANSWER_BYTES / 100


def test_rest_returns_the_load(site: TestClient) -> None:
    answer = site.get("/api/telemetry")
    assert answer.status_code == 200
    assert answer.json().keys() == Telemetry.model_fields.keys()
    assert answer.json()["audit_rows"] == site.get("/api/audit").json()["total"]


def test_every_number_of_a_load_test_is_in_its_report(site: TestClient) -> None:
    tests = site.get("/api/telemetry/runs").json()["mixed"]
    assert [test["name"] for test in tests] == ["before", "sqlite", "postgres"]
    for test in tests:
        path = runs.PLACES[0] / test["report"]
        assert (test["measured"] is not None) == path.is_file()
        if not path.is_file():
            continue
        report, shown = json.loads(path.read_text("utf-8")), test["measured"]
        load = report["mixed"]["http"]
        assert datetime.fromisoformat(shown["began"]) == datetime.fromisoformat(report["began"])
        assert shown["machine"].items() <= report["machine"].items()
        if "database" in report:
            assert shown["database"].items() <= report["database"].items()
        else:
            assert shown["database"]["product"] == f"SQLite {report['machine']['sqlite']}"
        assert shown["dataset"].items() <= report["dataset"].items()
        assert shown["successful_calls_per_second"] == load["successful_calls_per_second"]
        for name in ("clients", "reads", "seconds_of_each_run"):
            assert shown[name] == load[name]
        for name in ("runs", "calls", "median_ms", "p99_ms"):
            assert shown[name] == load["all"][name]
        assert shown["busy"] == load["all"]["by_code"].get("BUSY", 0)


def test_the_write_heavy_load_is_shown_over_all_runs_of_its_report(site: TestClient) -> None:
    shown = site.get("/api/telemetry/runs").json()["writes"]
    sets = list(json.loads((runs.PLACES[0] / shown["report"]).read_text("utf-8")).values())
    load = shown["measured"]
    assert [datetime.fromisoformat(at) for at in load["began"]] == [
        datetime.fromisoformat(one["began"]) for one in sets
    ]
    for one in sets:
        assert load["machine"].items() <= one["machine"].items()
        for database in ("sqlite", "postgresql"):
            assert load[database].items() <= one["databases"][database].items()
        assert (load["clients"], load["reads"], load["seconds_of_each_run"]) == (
            one["load"]["clients"], one["load"]["reads"], one["load"]["seconds"],
        )  # fmt: skip
    assert [one["servers"] for one in load["results"]] == [1, 4, 8]
    for result in load["results"]:
        for database in ("sqlite", "postgresql"):
            of_each_set = [
                one
                for part in sets
                for one in part["results"]
                if (one["database"], one["servers"]) == (database, result["servers"])
            ]
            first, second = of_each_set
            rates, p99s = (
                [*first[name], *second[name]]
                if name in first
                else [*first["all"][name], *second["all"][name]]
                for name in ("successful_calls_per_second_of_each_run", "p99_ms_of_each_run")
            )
            numbers = result[database]
            assert numbers["runs"] == len(rates) == len(p99s) == 10
            for spread, values in (
                (numbers["successful_calls_per_second"], rates),
                (numbers["p99_ms"], p99s),
            ):
                assert spread["median"] == pytest.approx(median(values), abs=0.01)
                assert (spread["min"], spread["max"]) == (min(values), max(values))
            assert numbers["calls"] == sum(one["all"]["calls"] for one in of_each_set)
            assert numbers["busy"] == sum(
                one["all"]["by_code"].get("BUSY", 0) for one in of_each_set
            )


def test_the_report_bears_out_what_the_page_says_about_the_write_heavy_load() -> None:
    """The sentences `writesFinding` and `notQuiet` in words.js. Reword them if this fails."""
    load = runs.read_reports().writes.measured
    assert load is not None
    one, *several = load.results
    assert one.postgresql.successful_calls_per_second.median < (
        one.sqlite.successful_calls_per_second.median
    )
    for result in several:
        gain = (
            result.postgresql.successful_calls_per_second.median
            / result.sqlite.successful_calls_per_second.median
        )
        assert 0.9 < gain < 1.1
        assert result.postgresql.busy == 0 < result.sqlite.busy
        assert result.postgresql.p99_ms.median * 5 < result.sqlite.p99_ms.median

    ahead: dict[int, list[bool]] = {4: [], 8: []}
    for part in json.loads((runs.PLACES[0] / runs.WRITES).read_text("utf-8")).values():
        rates = {
            (one["database"], one["servers"]): one["successful_calls_per_second_of_each_run"]
            for one in part["results"]
        }
        for servers in (1, 4, 8):
            is_ahead = [
                postgres > lite
                for lite, postgres in zip(
                    rates["sqlite", servers], rates["postgresql", servers], strict=True
                )
            ]
            if servers == 1:
                assert not any(is_ahead)
            else:
                ahead[servers] += is_ahead
    assert all(set(rounds) == {True, False} for rounds in ahead.values())


def test_the_races_are_shown_as_their_report_has_them(site: TestClient) -> None:
    answer = site.get("/api/telemetry/runs")
    assert len(answer.content) < MAX_ANSWER_BYTES / 50
    shown = answer.json()["races"]
    counts = ("succeeded", "invalid_state", "busy")
    assert [
        (
            race["database"]["product"].split()[0], race["callers"], race["servers"], race["runs"],
            *([race[code]["min"], race[code]["max"]] for code in counts),
        )
        for race in shown["measured"]
    ] == [
        ("PostgreSQL", 200, [1, 5], 20, [1, 1], [199, 199], [0, 0]),
        ("SQLite", 200, [1], 10, [1, 1], [199, 199], [0, 0]),
        ("PostgreSQL", 300, [8], 5, [1, 1], [299, 299], [0, 0]),
    ]  # fmt: skip
    for part in json.loads((runs.PLACES[0] / shown["report"]).read_text("utf-8")).values():
        for name, race in part["races"].items():
            if name.endswith(runs.RACE):
                assert set(race["winners_in_database_of_each_run"]) == {1}


def test_a_report_is_read_again_only_when_it_has_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = tmp_path / runs.REPORTS["before"]
    copy.write_text((runs.PLACES[0] / copy.name).read_text("utf-8"), "utf-8")
    monkeypatch.setattr(runs, "PLACES", (tmp_path,))
    first, again = (runs.read_reports().mixed[0].measured for _ in range(2))
    assert first is not None and first is again

    report = json.loads(copy.read_text("utf-8"))
    report["mixed"]["http"]["clients"] = 12345
    copy.write_text(json.dumps(report), "utf-8")
    changed = runs.read_reports().mixed[0].measured
    assert changed is not None and changed.clients == 12345


def test_a_report_that_is_missing_is_not_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runs, "PLACES", (tmp_path,))
    reports = runs.read_reports()
    assert [test.measured for test in reports.mixed] == [None] * 3
    assert (reports.writes.measured, reports.races.measured) == (None, None)


def test_every_run_has_a_name_in_both_languages() -> None:
    names = re.findall(r"^  testNames: {(.*)},$", (STATIC / "words.js").read_text("utf-8"), re.M)
    assert [re.findall(r"(\w+): \"", line) for line in names] == [list(runs.REPORTS)] * 2


def test_the_page_says_how_long_the_average_is() -> None:
    page = (STATIC / "load.js").read_text("utf-8")
    assert f"t.averageOf({telemetry.RECENT_SECONDS})" in page
