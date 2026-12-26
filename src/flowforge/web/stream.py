"""The board as a stream: a snapshot, and then deltas with only what has changed."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
from anyio import to_thread
from fastapi.sse import ServerSentEvent

from flowforge.store import ReadUpTo, Store, StoreBusy, Watcher, named_place, newest_place
from flowforge.web.board import read_board, read_delta

STOP_SECONDS = 0.25  # how often a stream with no news asks whether the server is stopping
MAX_FRAMES = 8  # kept for others who have got equally far


@dataclass(frozen=True)
class _Frame:
    place: ReadUpTo | None  # what it includes. None when there is no call yet
    event: ServerSentEvent


class BoardStream:
    """One read of the database serves every connection that has got equally far.

    The watcher finds a change at most four times a second. What was committed in between is merged
    into one frame, and so is what a slow connection could not take in time.

    Whoever is too far behind for a delta gets the one snapshot. Anyone can ask to go on after any
    call, so only the MAX_FRAMES frames that were used last are kept.
    """

    def __init__(self, store: Store) -> None:
        self._store = store
        self._watcher = Watcher(store, self._look)
        self._followers = 0
        self._reading = anyio.Lock()  # for whoever changes the next three
        self._newest: ReadUpTo | None = None
        # Up to the newest, by where they start. The one that was used last is at the end. The
        # snapshot is under None, and under the place of whoever got it instead of a delta.
        self._frames: dict[ReadUpTo | None, _Frame] = {}
        self._moved = anyio.Event()

    @asynccontextmanager
    async def followed(self) -> AsyncIterator[None]:
        """Has to be open around `events`."""
        self._followers += 1
        try:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(self._watcher.look)
                yield
                tasks.cancel_scope.cancel()
        finally:
            self._followers -= 1
            if not self._followers:
                self._frames.clear()  # from now on, nobody notices that they are outdated

    async def events(
        self, last_event_id: str | None, stopping: Callable[[], bool]
    ) -> AsyncIterator[ServerSentEvent]:
        """A connection that was lost goes on after the id. It gets a delta even when it missed
        nothing, so that the page can tell whether that id is still the same call.

        It ends when the database is busy. A browser then connects again by itself, which it would
        not do after an answer of 503."""
        place = None
        if last_event_id:
            try:
                place = await to_thread.run_sync(self._named_place, last_event_id)
            except StoreBusy:
                return
        while not stopping():
            try:
                frame = await self._frame_after(place)
            except StoreBusy:
                return
            yield frame.event
            place = frame.place
            while place == self._newest and not stopping():
                with anyio.move_on_after(STOP_SECONDS):
                    await self._moved.wait()

    def _named_place(self, name: str) -> ReadUpTo | None:
        with self._store.read() as tx:
            return named_place(tx, name)

    async def _frame_after(self, place: ReadUpTo | None) -> _Frame:
        async with self._reading:
            frame = self._frames.get(place)
            if frame is None:
                snapshot = self._frames.get(None)
                frame = await to_thread.run_sync(self._read, place, snapshot)
            self._keep(place, frame)
            return frame

    async def _look(self) -> None:
        async with self._reading:
            frame = await to_thread.run_sync(self._read, self._newest)
            if frame.place != self._newest:  # or the commit was none that the page shows
                self._keep(self._newest, frame)

    def _keep(self, start: ReadUpTo | None, frame: _Frame) -> None:
        if frame.place != self._newest:
            self._newest = frame.place
            self._frames.clear()
            self._moved.set()
            self._moved = anyio.Event()
        for key in (start, None) if frame.event.event == "snapshot" else (start,):
            self._frames.pop(key, None)
            self._frames[key] = frame
        while len(self._frames) > MAX_FRAMES:
            del self._frames[next(iter(self._frames))]

    def _read(self, after: ReadUpTo | None, snapshot: _Frame | None = None) -> _Frame:
        """What came after that place. When a delta cannot tell it, that is `snapshot`, or else a
        new one."""
        with self._store.read() as tx:
            delta = read_delta(tx, after) if after else None
            if snapshot and not delta:
                return snapshot
            board = delta or read_board(tx)
            # The same place as before when there is no new call. Otherwise the connections would
            # send each other from place to place, with nothing to tell.
            place = newest_place(tx, self._newest)
        event = ServerSentEvent(
            event="delta" if delta else "snapshot",
            id=place.name if place else "0",
            raw_data=board.model_dump_json(),
        )
        return _Frame(place, event)
