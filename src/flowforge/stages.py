"""The stages that one call passes: how long each took, and what it concluded.

What is kept here is stored and shown to people, so it has no argument, no text of a request and no
token. The conclusions are codes, and a fingerprint is cut to the length that a user sees.
"""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal

from opentelemetry import trace  # which the MCP SDK needs. It does nothing without an exporter

from flowforge.core.errors import DomainError
from flowforge.store import StoreBusy

FINGERPRINT_LENGTH = 12

StageName = Literal["identity", "policy", "rehearsal", "confirmation", "execution", "audit"]
# These are stored, so a code can be added but not renamed.
Conclusion = Literal[
    # identity: the user of the process, or the one of the bearer token
    "process",
    "token",
    # policy
    "allowed",
    "denied",
    # rehearsal
    "ok",
    # confirmation
    "token_issued",
    "token_accepted",
    "token_wrong",
    "client_agreed",
    "client_declined",
    # execution. The last two compare its fingerprint with the one that was confirmed
    "read",
    "write",
    "write_matched",
    "write_mismatched",
    # audit
    "written",
    # rehearsal, confirmation or execution, when it was cut short
    "refused",
    "busy",
    "failed",
]

_tracer = trace.get_tracer("flowforge")


class Stages:
    """A stopwatch. Each stage lasts from the end of the one before, so waiting for a lock counts
    for the stage that needs it.

    A stage that runs twice, as the policy does around a confirmation, stays one stage. Its times
    are added up, and its last conclusion counts.
    """

    def __init__(self) -> None:
        self._done: dict[StageName, dict[str, Any]] = {}
        self._since = time.perf_counter()

    def __contains__(self, name: StageName | None) -> bool:
        return name in self._done

    def resume(self) -> None:
        """Leaves out the time since the last stage, which the SDK spent."""
        self._since = time.perf_counter()

    def end(self, name: StageName, conclusion: Conclusion, fingerprint: str | None = None) -> None:
        now = time.perf_counter()
        seconds, self._since = now - self._since, now
        before = self._done[name]["ms"] if name in self._done else 0.0
        stage = {"name": name, "conclusion": conclusion, "ms": before + seconds * 1000}
        if fingerprint is not None:
            stage["fingerprint"] = fingerprint[:FINGERPRINT_LENGTH]
        self._done[name] = stage
        _add_span(name, conclusion, seconds)

    @contextmanager
    def cut_short(self, name: StageName | None) -> Iterator[None]:
        """Ends this stage when the block raises. None is for a block that belongs to no stage.

        A refusal keeps the conclusion that the stage already has, because that one is more exact.
        Any other error replaces it, because what was concluded has been rolled back.
        """
        try:
            yield
        except Exception as error:
            if name and not (isinstance(error, DomainError) and name in self):
                self.end(name, _why(error))
            raise

    def as_json(self) -> list[dict[str, Any]]:
        """In the order in which the call first reached them."""
        return [stage | {"ms": round(stage["ms"], 3)} for stage in self._done.values()]


def _why(error: Exception) -> Conclusion:
    if isinstance(error, DomainError):
        return "refused"
    return "busy" if isinstance(error, StoreBusy) else "failed"


def _add_span(name: StageName, conclusion: Conclusion, seconds: float) -> None:
    """Under the span that the SDK has open for the message."""
    end = time.time_ns()
    span = _tracer.start_span(
        f"flowforge {name}",
        start_time=end - round(seconds * 1e9),
        attributes={"flowforge.conclusion": conclusion},
    )
    span.end(end)
