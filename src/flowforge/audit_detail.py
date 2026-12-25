"""What an audit row records about its call, and the one place that writes and reads it.

Rows are never rewritten, so what is stored is a format. The fields of `AuditDetail`, the names in
`EVENTS` and the fields of the events are its keys. Renaming one needs a way to read the old rows.
"""

from collections.abc import Mapping
from dataclasses import asdict
from typing import Annotated, Any

from pydantic import BaseModel, PlainSerializer, TypeAdapter, ValidationError

from flowforge.core.definition import Scalar, VersionStatus
from flowforge.core.state import (
    Event,
    FlowTaken,
    InstanceCompleted,
    InstanceRerouted,
    InstanceResubmitted,
    InstanceReturned,
    Notified,
    TaskApproved,
    TaskCancelled,
    TaskCreated,
    TaskRejected,
    TaskTransferred,
    TokensJoined,
)

EVENTS: Mapping[str, type[Event]] = {
    "FlowTaken": FlowTaken,
    "TokensJoined": TokensJoined,
    "TaskCreated": TaskCreated,
    "TaskApproved": TaskApproved,
    "TaskRejected": TaskRejected,
    "TaskCancelled": TaskCancelled,
    "TaskTransferred": TaskTransferred,
    "Notified": Notified,
    "InstanceReturned": InstanceReturned,
    "InstanceResubmitted": InstanceResubmitted,
    "InstanceRerouted": InstanceRerouted,
    "InstanceCompleted": InstanceCompleted,
}
_NAMES = {kind: name for name, kind in EVENTS.items()}
_READERS = {name: TypeAdapter[Event](kind) for name, kind in EVENTS.items()}


def _stored_event(event: Event) -> dict[str, Any]:
    values = asdict(event).items()
    return {"type": _NAMES[type(event)]} | {
        name: sorted(value) if isinstance(value, frozenset) else value for name, value in values
    }


StoredEvent = Annotated[Event, PlainSerializer(_stored_event)]


class Change(BaseModel):
    before: Scalar | None  # None when the field was empty
    after: Scalar | None


class AuditDetail(BaseModel):
    """A call sets the fields that it has something to say about, and only those are stored."""

    task_id: str | None = None
    comment: str | None = None
    form: dict[str, Scalar] | None = None  # as first submitted. Only for a start
    changes: dict[str, Change] | None = None  # to the form, by field. Only for a resubmission
    process_key: str | None = None
    version_no: int | None = None
    replaces_version: int | None = None
    definition_sha256: str | None = None
    valid: bool | None = None
    version_status: VersionStatus | None = None
    path: list[str] = []  # the nodes of a dry run
    backtest: dict[str, int] | None = None  # how many past requests a draft treats how
    events: list[StoredEvent] = []
    recipients: list[str] = []  # who was reminded
    is_replay: bool = False  # a repeated start, which created nothing
    filters: dict[str, str] = {}
    total_matches: int | None = None
    resource: str | None = None  # the URI, when a resource was read and no tool was called
    prompt: str | None = None  # its name, when it was a prompt that read the resource


def write_detail(detail: AuditDetail) -> dict[str, Any]:
    return detail.model_dump(exclude_unset=True)


def read_detail(stored: Mapping[str, Any] | None) -> AuditDetail:
    """A refused call has no detail. Another version of this program can share the database, so
    whatever this one cannot read is left out: a key, an event, or a value of another shape."""
    kept: dict[str, Any] = {}
    for name, value in (stored or {}).items():
        if name == "events":
            value = [event for event in map(_read_event, _listed(value)) if event is not None]
        if name in AuditDetail.model_fields and _fits(name, value):
            kept[name] = value
    return AuditDetail.model_validate(kept)


def read_whole_detail(stored: Mapping[str, Any] | None) -> AuditDetail | None:
    """None when this version cannot read all of it. For a reader that must not miss anything."""
    detail = read_detail(stored)
    return detail if write_detail(detail) == (stored or {}) else None


def _listed(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _read_event(stored: Any) -> Event | None:
    try:
        return _READERS[stored["type"]].validate_python(stored)
    except (KeyError, TypeError, ValidationError):
        return None


def _fits(name: str, value: Any) -> bool:
    try:
        AuditDetail.model_validate({name: value})
    except ValidationError:
        return False
    return True
