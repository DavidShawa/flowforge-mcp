"""What a use case hands back: a result for the caller, and what the audit row needs."""

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any, Generic, TypeVar

from pydantic import BaseModel

from flowforge.core.state import Event
from flowforge.store import TargetType
from flowforge.views import InstanceView

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class Done(Generic[T]):
    """A result plus what the audit row needs. `detail` must be JSON-safe."""

    data: T
    target_type: TargetType | None = None
    target_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


def audit_detail(instance: InstanceView, events: Iterable[Event]) -> dict[str, Any]:
    return {
        "process_key": instance.process_key,
        "version_no": instance.version_no,
        "events": _json_events(events),
    }


def _json_events(events: Iterable[Event]) -> list[dict[str, Any]]:
    return [
        {"type": type(event).__name__}
        | {k: sorted(v) if isinstance(v, frozenset) else v for k, v in asdict(event).items()}
        for event in events
    ]
