"""Notices what any process commits, for those in this process who follow the database."""

import logging
from collections.abc import Awaitable, Callable

import anyio
from anyio import to_thread

from flowforge.store.database import Store

logger = logging.getLogger(__name__)

POLL_SECONDS = 0.25


class Watcher:
    """Calls `tell` after a commit, and again until it succeeds.

    Everyone who follows runs `look` for as long as they do, and they take turns at looking. So one
    look serves all of them, nothing looks when nobody follows, and nothing is left to stop when the
    server ends.
    """

    def __init__(self, store: Store, tell: Callable[[], Awaitable[None]]) -> None:
        self._store = store
        self._tell = tell
        self._turn = anyio.Lock()

    async def look(self) -> None:
        """Until it is cancelled. Whoever gets the turn calls `tell` once at first."""
        async with self._turn:
            with self._store.watch() as changed:
                is_behind = is_failing = False
                while True:
                    try:
                        is_behind = await to_thread.run_sync(changed) or is_behind
                        if is_behind:
                            await self._tell()
                        is_behind = is_failing = False
                    except Exception:
                        if not is_failing:
                            logger.exception("Changes could not be read. Trying again.")
                        is_failing = True
                    await anyio.sleep(POLL_SECONDS)
