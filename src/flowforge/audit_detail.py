"""What an audit row records about its call, and the one place that writes and reads it.

Rows are never rewritten, so what is stored is a format. The fields of `AuditDetail`, the names in
`EVENTS` and the fields of the events are its keys. Renaming one needs a way to read the old rows.
"""

from collections.abc import Mapping
from dataclasses import asdict
from typing import Annotated, Any

from pydantic import BaseModel, PlainSerializer, TypeAdapter

from flowforge.core.definition import Scalar, VersionStatus
from flowforge.core.state import (
    Event,
    FlowTaken,
    InstanceCompleted,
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
    "InstanceCompleted": InstanceCompleted,
}
_NAMES = {kind: name for name, kind in EVENTS.items()}
_READERS = {name: TypeAdapter[Event](kind) for name, kind in EVENTS.items()}


def _stored_event(event: Event) -> dict[str, Any]:
    values = asdict(event).items()
    return {"type": _NAMES[type(event)]} | {
        name: sorted(value) if isinstance(value, frozenset) else value for name, value in values
    }


class Change(BaseModel):
    before: Scalar | None  # None when the field was empty
    after: Scalar | None


class AuditDetail(BaseModel):
    """A call sets the fields that it has something to say about, and only those are stored."""

    task_id: str | None = None
    comment: str | None = None
    changes: dict[str, Change] | None = None  # to the form, by field. Only for a resubmission
    process_key: str | None = None
    version_no: int | None = None
    replaces_version: int | None = None
    definition_sha256: str | None = None
    valid: bool | None = None
    version_status: VersionStatus | None = None
    path: list[str] = []  # the nodes of a dry run
    events: list[Annotated[Event, PlainSerializer(_stored_event)]] = []
    recipients: list[str] = []  # who was reminded
    is_replay: bool = False  # a repeated start, which created nothing
    filters: dict[str, str] = {}
    total_matches: int | None = None


def write_detail(detail: AuditDetail) -> dict[str, Any]:
    return detail.model_dump(exclude_unset=True)


def read_detail(stored: Mapping[str, Any] | None) -> AuditDetail:
    """A refused call has no detail. Another version of this program can share the database, so an
    event or a key that this one does not know is left out."""
    detail = dict(stored or {})
    if "events" in detail:
        detail["events"] = [
            _READERS[event["type"]].validate_python(event)
            for event in detail["events"]
            if event["type"] in EVENTS
        ]
    return AuditDetail.model_validate(detail)
