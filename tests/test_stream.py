"""The stream of the live page: what it sends, how often it reads, and how the page applies it."""

import gc
import json
import re
import shutil
import socket
import subprocess
import time
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.client import HTTPResponse
from pathlib import Path
from threading import Thread
from typing import Any, NamedTuple

import pytest
import uvicorn
from definitions import PURCHASE, purchase
from fastapi.sse import ServerSentEvent
from office import Office
from test_query_plans import plans, scans

from flowforge import web
from flowforge.examples import load_example
from flowforge.store import Store, Tx, feed, newest_place
from flowforge.web import board
from flowforge.web.board import read_board, read_delta
from flowforge.web.stream import MAX_FRAMES

MOST_BYTES = 10_000  # of the frame after one call
SCRIPT = Path(web.__file__).parent / "static/board.js"


class CountedStore(Store):
    reads = watchers = looks = 0

    @contextmanager
    def read(self) -> Iterator[Tx]:
        self.reads += 1
        with super().read() as tx:
            yield tx

    @contextmanager
    def watch(self) -> Iterator[Callable[[], bool]]:
        self.watchers += 1
        with super().watch() as changed:

            def look() -> bool:
                self.looks += 1
                return changed()

            try:
                yield look
            finally:
                self.watchers -= 1

    def settle(self) -> None:
        """Until the watcher has looked at everything that is committed now."""
        wait_until(lambda after=self.looks + 3: self.looks >= after)  # type: ignore[misc]


def wait_until(happened: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not happened():
        assert time.monotonic() < deadline
        time.sleep(0.002)


class Frame(NamedTuple):
    event: str
    id: str
    data: dict[str, Any]
    size: int

    @property
    def newest(self) -> int:
        """The highest id. On PostgreSQL, more follows it in the id of the frame."""
        return int(self.id.partition("-")[0])

    @property
    def calls(self) -> list[int]:
        return [entry["id"] for entry in self.data["activity"]]


def next_frame(stream: HTTPResponse) -> Frame:
    lines: list[bytes] = []
    while True:
        line = stream.readline()
        assert line, "the stream has ended"
        if line != b"\n":
            lines.append(line)
            continue
        fields = dict(one.decode().rstrip("\n").split(": ", 1) for one in lines if one[:1] != b":")
        if fields:
            size = sum(map(len, lines)) + 1
            return Frame(fields["event"], fields["id"], json.loads(fields["data"]), size)
        lines = []


class Site:
    def __init__(self, store: CountedStore, url: str) -> None:
        self.store = store
        self._url = url

    def open(self, last_event_id: str | None = None) -> HTTPResponse:
        headers = {} if last_event_id is None else {"Last-Event-ID": last_event_id}
        request = urllib.request.Request(f"{self._url}/events", headers=headers)
        stream: HTTPResponse = urllib.request.urlopen(request, timeout=10)
        return stream


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feed, "POLL_SECONDS", 0.01)


@pytest.fixture
def site(empty_office: Office) -> Iterator[Site]:
    store = CountedStore(empty_office.path)
    app = web.create_app(store, lambda: server.should_exit)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    with socket.create_server(("127.0.0.1", 0)) as listener:
        thread = Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            yield Site(store, f"http://127.0.0.1:{listener.getsockname()[1]}")
        finally:
            server.should_exit = True
            thread.join()


# --- What is sent ---


def test_one_call_sends_only_what_it_changed(quick: None, office: Office, site: Site) -> None:
    for _ in range(5):
        office.buy()
    with site.open() as stream:
        first = next_frame(stream)
        assert first.event == "snapshot" and len(first.data["requests"]) == 5

        office.buy()
        started = next_frame(stream)
        assert started.event == "delta" and started.size <= MOST_BYTES
        assert [request["id"] for request in started.data["requests"]] == ["REQ-0006"]
        assert started.data["processes"] == []
        assert started.calls == [first.newest + 1] == [started.newest]

        office.pending("maya")
        looked_up = next_frame(stream)
        assert looked_up.data["requests"] == looked_up.data["processes"] == []
        assert looked_up.calls == [started.newest + 1]


def test_a_change_to_a_process_sends_only_the_version_that_changed(
    quick: None, empty_office: Office, site: Site
) -> None:
    definition = load_example("equipment_request")  # the largest example
    empty_office.publish(definition)
    with site.open() as stream:
        next_frame(stream)
        key = {"process_key": definition["key"]}
        empty_office.ok("alice", "create_draft_from_published", **key)
        drafted = next_frame(stream)
        empty_office.ok("alice", "publish_process", **key)
        published = next_frame(stream)
    for frame, current, status in ((drafted, 1, "draft"), (published, 2, "published")):
        assert frame.size <= MOST_BYTES
        [process] = frame.data["processes"]
        assert process["current_version"] == current
        assert [(v["version_no"], v["status"]) for v in process["versions"]] == [(2, status)]


def test_calls_in_quick_succession_are_merged(office: Office, site: Site) -> None:
    with site.open() as stream:
        last = next_frame(stream).newest
        begin = time.monotonic()
        for _ in range(40):
            office.pending("maya")
        frames = []
        while not frames or frames[-1].newest < last + 40:
            frames.append(next_frame(stream))
        seconds = time.monotonic() - begin
    assert len(frames) <= 10 * seconds + 1 and len(frames) < 40
    told = [id_ for frame in frames for id_ in reversed(frame.calls)]
    assert told == list(range(last + 1, last + 41))


# --- How often the database is read ---


@pytest.mark.sqlite(reason="there, a commit in any other database of the server counts too")
def test_twenty_connections_cost_one_read_for_each_call(
    quick: None, office: Office, site: Site
) -> None:
    streams = [site.open() for _ in range(20)]
    try:
        assert len({next_frame(stream).id for stream in streams}) == 1
        site.store.settle()
        assert site.store.watchers == 1
        assert site.store.reads <= 2, "one for the snapshot, and one for the first look"

        for _ in range(3):
            before = site.store.reads
            office.buy()
            frames = [next_frame(stream) for stream in streams]
            site.store.settle()
            assert all(frame == frames[0] for frame in frames) and frames[0].event == "delta"
            assert site.store.reads == before + 1
    finally:
        for stream in streams:
            stream.close()
    wait_until(lambda: site.store.watchers == 0)


def test_who_comes_after_a_pause_gets_the_board_of_now(
    quick: None, office: Office, site: Site
) -> None:
    with site.open() as stream:
        next_frame(stream)
    wait_until(lambda: site.store.watchers == 0)
    office.buy()
    with site.open() as stream:
        assert len(next_frame(stream).data["requests"]) == 1


# --- After a lost connection ---


def test_a_client_that_comes_back_gets_what_it_missed_once(
    quick: None, office: Office, site: Site
) -> None:
    office.buy()
    with site.open() as stream:
        first = next_frame(stream)
    office.approve("maya")
    office.buy()
    with site.open(first.id) as stream:
        missed = next_frame(stream)
        assert missed.event == "delta"
        assert [r["id"] for r in missed.data["requests"]] == ["REQ-0002", "REQ-0001"]
        count = len(missed.calls)
        assert count >= 3  # the approval also listed the tasks
        assert missed.calls == [first.newest + number for number in range(count, 0, -1)]
        office.buy()
        last = next_frame(stream)
        assert last.calls == [missed.newest + 1]
    with site.open(last.id) as stream:
        nothing = next_frame(stream)
        assert (nothing.event, nothing.newest, nothing.calls) == ("delta", last.newest, [])


def test_a_client_too_far_behind_gets_a_snapshot(
    quick: None, office: Office, site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(board, "MAX_ACTIVITY", 3)
    with site.open() as stream:
        last = next_frame(stream).id
    for _ in range(3):
        office.buy()
    with site.open(last) as stream:
        assert next_frame(stream).event == "delta"
    office.buy()
    with site.open(last) as stream:
        frame = next_frame(stream)
        assert frame.event == "snapshot" and len(frame.data["requests"]) == 4


def test_whatever_ids_are_sent_only_a_few_frames_are_kept(
    office: Office, site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Of 40 clients that come back at different places, those too far behind share one snapshot."""
    boards = 0

    def counted(tx: Tx) -> board.Board:
        nonlocal boards
        boards += 1
        return read_board(tx)

    def frames_in_memory() -> int:
        gc.collect()
        return sum(isinstance(thing, ServerSentEvent) for thing in gc.get_objects())

    monkeypatch.setattr("flowforge.web.stream.read_board", counted)
    monkeypatch.setattr(board, "MAX_ACTIVITY", 20)
    places = []
    for _ in range(40):
        office.pending("maya")
        with office.store.read() as tx:
            place = newest_place(tx)
        assert place is not None
        places.append(place.name)
    before = frames_in_memory()
    with site.open() as idle:
        next_frame(idle)
        seen: Counter[str] = Counter()
        for last in places:
            with site.open(last) as other:
                seen[next_frame(other).event] += 1
        assert seen == {"snapshot": 19, "delta": 21}
        assert boards == 1
        own = 1  # an open connection has the last frame that it was sent
        wait_until(lambda: frames_in_memory() - before <= MAX_FRAMES + own)


@pytest.mark.parametrize(
    "last",
    [
        "0",
        "999",
        "-1",
        "x",
        "\u00b2",
        "9" * 30,
        "1-",
        "1-9:1:",
        "1-7:7:\x7f",
        f"1-{10**15}:{10**15}:",
    ],
)
def test_an_id_that_no_call_has_gets_a_snapshot(office: Office, site: Site, last: str) -> None:
    with site.open(last) as stream:
        assert next_frame(stream).event == "snapshot"


def test_a_reset_sends_a_snapshot(quick: None, office: Office, site: Site) -> None:
    with site.open() as stream:
        before = next_frame(stream)
        office.store.reset()
        frame = next_frame(stream)
        assert (frame.event, frame.id, frame.data["processes"]) == ("snapshot", "0", [])
        office.publish(purchase())
        while not frame.data["processes"]:
            frame = next_frame(stream)
    # The ids have come back, but the page can tell by the time that they are other calls.
    with site.open(before.id) as stream:
        assert next_frame(stream).data["after"] != before.data["activity"][0]["at"]


# --- How the page applies it ---


def test_the_page_keeps_as_much_as_the_server_sends() -> None:
    limits = dict(re.findall(r"^const (\w+) = (\d+);$", SCRIPT.read_text("utf-8"), re.M))
    assert {name: int(value) for name, value in limits.items()} == {
        "MOST_REQUESTS": board.MAX_REQUESTS,
        "MOST_ACTIVITY": board.MAX_ACTIVITY,
    }


needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="runs the script of the page in Node.js"
)


def follow_as_the_page(script: Path, first: dict[str, Any], frames: list[dict[str, Any]]) -> None:
    """After each delta, the page has to have this board, and to know which calls were new."""
    code = f"""
        import {{ applied, newsSince }} from "./{script.name}";
        import assert from "node:assert/strict";
        import {{ readFileSync }} from "node:fs";
        const {{ first, frames }} = JSON.parse(readFileSync(0));
        let board = first;
        for (const {{ delta, board: right }} of frames) {{
          const before = board;
          board = applied(before, delta);
          assert.deepEqual(board, right);
          assert.deepEqual(newsSince(before, board), delta.activity.toReversed());
        }}
        assert.equal(applied(first, frames.at(-1).delta), null);
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", code],
        input=json.dumps({"first": first, "frames": frames}),
        cwd=script.parent,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@needs_node
def test_the_page_has_the_same_board_as_one_that_was_just_opened(
    empty_office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(board, "MAX_REQUESTS", 3)
    monkeypatch.setattr(board, "MAX_ACTIVITY", 6)
    script = SCRIPT.read_text("utf-8")
    script = script.replace("MOST_REQUESTS = 100;", "MOST_REQUESTS = 3;")
    script = script.replace("MOST_ACTIVITY = 200;", "MOST_ACTIVITY = 6;")
    (tmp_path / "board.mjs").write_text(script, "utf-8")

    office = empty_office
    key = {"process_key": PURCHASE}
    office.publish(load_example("supplier_onboarding"))
    steps: list[Callable[[], object]] = [
        lambda: office.ok("alice", "create_process", definition=purchase()),
        lambda: office.ok("alice", "publish_process", **key),
        *[office.buy] * 4,
        lambda: office.reject("maya", "Too expensive", "REQ-0004"),
        lambda: office.approve("maya", "REQ-0001"),  # not among the newest any more
        lambda: office.resubmit(instance_id="REQ-0004"),
        lambda: office.transfer("maya", "marcus", "REQ-0003", comment="On leave"),
        lambda: office.ok("dana", "remind_approvers", instance_id="REQ-0002"),
        lambda: [office.pending("maya") for _ in range(5)],
        lambda: office.call("dana", "publish_process", **key),  # refused
        lambda: office.ok("alice", "create_draft_from_published", **key),
        lambda: office.ok("alice", "update_process_draft", definition=purchase(9), **key),
        lambda: office.ok("alice", "publish_process", **key),
    ]
    frames = []
    with office.store.read() as tx:
        first = read_board(tx).model_dump(mode="json")
        place = newest_place(tx)
    for step in steps:
        step()
        with office.store.read() as tx:
            assert place is not None
            delta = read_delta(tx, place)
            assert delta is not None
            place = newest_place(tx)
            now = read_board(tx).model_dump(mode="json")
        frames.append({"delta": delta.model_dump(mode="json"), "board": now})

    follow_as_the_page(tmp_path / "board.mjs", first, frames)


# --- What is read ---


def test_look_ups_do_not_push_out_the_calls_that_did_something(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(board, "MAX_ACTIVITY", 3)
    office.buy()
    for _ in range(5):
        office.pending("maya")
    with office.store.read() as tx:
        activity = read_board(tx).activity
    assert [entry.id for entry in activity] == [8, 7, 6, 3, 2, 1]
    assert [entry.tool for entry in activity if not entry.lookup] == [
        "start_process_instance",
        "publish_process",
        "create_process",
    ]


@pytest.mark.sqlite(reason="it reads the plans of SQLite")
def test_a_delta_reads_no_whole_table(office: Office) -> None:
    with office.store.read() as tx:
        place = newest_place(tx)
    assert place is not None
    office.buy()

    def delta() -> None:
        with office.store.read() as tx:
            assert read_delta(tx, place)

    whole = [
        " ".join(sql.split()) for sql, steps in plans(office.store, delta) if scans((sql, steps))
    ]
    assert whole == ["SELECT count(*) AS count_1 FROM instances"]  # from an index


@pytest.mark.sqlite(reason="it reads the plans of SQLite")
def test_the_activity_is_read_from_the_end_of_the_log(office: Office) -> None:
    def activity() -> None:
        with office.store.read() as tx:
            board._newest_activity(tx)

    seen = plans(office.store, activity)
    assert len(seen) == 2 and not any(scans(plan) for plan in seen)
    assert not any("TEMP B-TREE" in step for _, steps in seen for step in steps)
