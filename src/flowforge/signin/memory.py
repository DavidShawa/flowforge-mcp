"""What lives for minutes and is lost at a restart. All of it grows without a sign-in, so all of it
has a limit."""

import hashlib
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Generic, TypeVar

T = TypeVar("T")

FREE_TRIES = 5
WAIT = timedelta(seconds=30)
FORGET_TRIES_AFTER = timedelta(minutes=15)
SLOTS = 4096


class Expiring(Generic[T]):
    """When it is full, the oldest entry makes room."""

    def __init__(self, lifetime: timedelta, limit: int, now: Callable[[], datetime]) -> None:
        self._lifetime = lifetime
        self._limit = limit
        self._now = now
        self._entries: dict[str, tuple[datetime, T]] = {}  # oldest first

    def __len__(self) -> int:
        return len(self._entries)

    def put(self, key: str, value: T) -> None:
        self.drop(key)
        if len(self._entries) >= self._limit:
            del self._entries[next(iter(self._entries))]
        self._entries[key] = self._now() + self._lifetime, value

    def get(self, key: str) -> T | None:
        until, value = self._entries.get(key, (None, None))
        if until is None or until <= self._now():
            self.drop(key)
            return None
        return value

    def drop(self, key: str) -> None:
        self._entries.pop(key, None)


class Tries:
    """After five wrong passwords in a row, a name has to wait before each further try.

    Names share a fixed number of slots and nothing is pushed out. So a flood of invented names
    cannot reset the count of a user, and it cannot tell a user from a name that does not exist. It
    can make others wait, but anyone who knows a name can do that to its user anyway.
    """

    def __init__(self, now: Callable[[], datetime]) -> None:
        self._now = now
        self._slots: dict[int, tuple[int, datetime]] = {}

    def admit(self, name: str) -> bool:
        """Counts the try before its password is checked, so many at once cannot slip through."""
        now = self._now()
        count, last = self._slots.get(_slot(name), (0, now))
        if last + FORGET_TRIES_AFTER <= now:
            count = 0
        if count >= FREE_TRIES and now < last + WAIT:
            return False
        self._slots[_slot(name)] = count + 1, now
        return True

    def clear(self, name: str) -> None:
        self._slots.pop(_slot(name), None)


def _slot(name: str) -> int:
    return int.from_bytes(hashlib.sha256(name.encode()).digest()[:8]) % SLOTS
