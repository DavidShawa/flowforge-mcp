"""How much is stored, and how the calls of the last minute went. Read-only."""

import statistics
import threading
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import islice
from math import ceil
from typing import Any

from pydantic import BaseModel

from flowforge.store import (
    CallTiming,
    LogPlace,
    Store,
    audit_size,
    database_name,
    newest_instances,
    newest_timings,
    place_of,
    timings_of,
)
from flowforge.web.fitting import those_that_fit

WINDOW_SECONDS = 60
RECENT_SECONDS = 5
MAX_NEW_CALLS = 5_000  # in one update, which bounds what it can cost
MAX_SKIPPED = 10_000  # ids that an update looks up again. A statement takes 65,535 parameters
# The row of a call that found the database busy says when the call failed, and is then written up
# to two busy timeouts later. So rows can be this much out of order.
LATEST = timedelta(seconds=10)


class ToolLatency(BaseModel):
    """Of the calls whose stages were measured. A resource counts for the tool in its audit row."""

    tool: str
    calls: int
    median_ms: float
    p99_ms: float  # the slowest call when there are fewer than 100


class Telemetry(BaseModel):
    database: str
    requests: int
    audit_rows: int  # at most so many when it is not exact, as on PostgreSQL
    audit_rows_are_exact: bool
    until: datetime  # the end of the window, which has whole seconds only
    # Oldest first. None for a second that was not read, because more than MAX_NEW_CALLS came after.
    calls_of_each_second: list[int | None]
    calls: int
    calls_per_second: float | None  # on average over the last RECENT_SECONDS
    invalid_state: int
    busy: int  # without those whose audit row could not be written either
    tools: list[ToolLatency]  # by name, so that a row stays where it is


@dataclass
class _Second:
    calls: int = 0
    errors: Counter[str | None] = field(default_factory=Counter)
    ms: dict[str, list[float]] = field(default_factory=dict)  # by tool

    def add(self, call: CallTiming) -> None:
        self.calls += 1
        self.errors[call.error_code] += 1
        if call.stages is not None:
            self.ms.setdefault(call.tool, []).append(_server_ms(call.stages))


def _server_ms(stages: Sequence[dict[str, Any]]) -> float:
    """Without the confirmation, which can include the time that a person took to answer."""
    return float(sum(stage["ms"] for stage in stages if stage["name"] != "confirmation"))


def _utc_now() -> datetime:
    return datetime.now(UTC)


class LoadMeter:
    """Remembers the last minute, so that an update reads only the calls since the one before.

    An answer is good until the next whole second. So the database is read once a second at most,
    however many pages ask, and not at all while nobody does.
    """

    def __init__(self, store: Store, now: Callable[[], datetime] = _utc_now) -> None:
        self._store = store
        self._now = now
        self._turn = threading.Lock()  # for whoever changes the rest
        self._answer: Telemetry | None = None
        self._last: LogPlace | None = None  # the newest call that was read
        self._seconds: dict[int, _Second] = {}  # by the time of their start
        self._read_from = 0  # the first second of which every call was read
        # Ids below the newest that had no row yet, and the second in which that was seen. On
        # PostgreSQL a call can commit after one with a higher id. Or never, if it was rolled back.
        self._skipped: dict[int, int] = {}

    def read(self) -> Telemetry:
        with self._turn:
            until = self._now().replace(microsecond=0)
            if self._answer is None or self._answer.until != until:
                self._answer = self._update(until)
            return self._answer

    def _update(self, until: datetime) -> Telemetry:
        end = int(until.timestamp())
        start = end - WINDOW_SECONDS
        since = until - timedelta(seconds=WINDOW_SECONDS) - LATEST
        with self._store.read() as tx:
            last = self._last
            was_reset = last is not None and place_of(tx, last.id) != last
            new, read_after = newest_timings(tx, None if was_reset else last, since, MAX_NEW_CALLS)
            late = timings_of(tx, self._skipped) if self._skipped and not was_reset else []
            database, (audit_rows, are_exact) = database_name(tx), audit_size(tx)
            _, requests = newest_instances(tx, 1)

        if was_reset:
            self._last, self._read_from = None, 0
            self._seconds.clear()
            self._skipped.clear()
        if len(new) == MAX_NEW_CALLS:
            self._read_from = int(new[-1].at.timestamp()) + 1
        if new:
            self._last = LogPlace(new[0].id, new[0].at)
        for call in late:
            del self._skipped[call.id]
        for id_ in _missing(new, read_after):
            self._skipped[id_] = end
        self._skipped = {id_: seen for id_, seen in self._skipped.items() if seen >= start}
        for id_ in list(self._skipped)[:-MAX_SKIPPED]:  # those that were seen first
            del self._skipped[id_]
        for call in (*new, *late):
            self._seconds.setdefault(int(call.at.timestamp()), _Second()).add(call)
        first = max(start, self._read_from)
        self._seconds = {at: second for at, second in self._seconds.items() if at >= first}

        counts = [
            None if at < first else self._seconds[at].calls if at in self._seconds else 0
            for at in range(start, end)
        ]
        recent = [count for count in counts[-RECENT_SECONDS:] if count is not None]
        window = [second for at, second in self._seconds.items() if at < end]
        errors = sum((second.errors for second in window), Counter[str | None]())
        return Telemetry(
            database=database,
            requests=requests,
            audit_rows=audit_rows,
            audit_rows_are_exact=are_exact,
            until=until,
            calls_of_each_second=counts,
            calls=sum(second.calls for second in window),
            calls_per_second=round(statistics.mean(recent), 1) if recent else None,
            invalid_state=errors["INVALID_STATE"],
            busy=errors["BUSY"],
            tools=list(those_that_fit(_latencies(window))),
        )


def _missing(calls: Sequence[CallTiming], read_after: int) -> Iterator[int]:
    """The ids between these calls, newest first, and those from `read_after` on. Bounded, because
    the numbers jump when rows are copied into the database."""
    read = {call.id for call in calls}
    ids = range(calls[0].id, read_after, -1) if calls else ()
    return islice((id_ for id_ in ids if id_ not in read), MAX_NEW_CALLS)


def _latencies(window: Sequence[_Second]) -> list[ToolLatency]:
    names = sorted({tool for second in window for tool in second.ms})
    return [_latency(tool, [ms for s in window for ms in s.ms.get(tool, ())]) for tool in names]


def _latency(tool: str, values: list[float]) -> ToolLatency:
    """The same definitions as in bench/stats.py, so that both can be compared."""
    values.sort()
    return ToolLatency(
        tool=tool,
        calls=len(values),
        median_ms=round(statistics.median(values), 2),
        p99_ms=round(values[ceil(0.99 * len(values)) - 1], 2),
    )
