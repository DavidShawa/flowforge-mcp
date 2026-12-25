"""Keeps a long answer short enough for a page."""

from collections.abc import Iterable, Iterator
from typing import TypeVar

from pydantic import BaseModel

MAX_ANSWER_BYTES = 500_000

Item = TypeVar("Item", bound=BaseModel)


def those_that_fit(items: Iterable[Item]) -> Iterator[Item]:
    """The first items, as many as fit into MAX_ANSWER_BYTES. The very first is always there."""
    room = MAX_ANSWER_BYTES
    for place, item in enumerate(items):
        room -= len(item.model_dump_json().encode())
        if place and room < 0:
            return
        yield item
