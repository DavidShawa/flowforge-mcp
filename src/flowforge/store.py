from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from sqlalchemy.orm import Session

from flowforge.core.definition import ProcessDefinition, ValidatedDefinition
from flowforge.core.directory import Directory, UserId
from flowforge.core.engine import InstanceId, InstanceState, Notified, TaskId

Tx = Session


@dataclass(frozen=True)
class VersionRecord:
    id: int
    process_key: str
    version_no: int
    status: Literal["draft", "published"]
    definition: ProcessDefinition


@dataclass(frozen=True)
class ProcessRecord:
    key: str
    name: str
    current: VersionRecord | None
    draft: VersionRecord | None


@dataclass(frozen=True)
class InstanceRecord:
    version: VersionRecord
    defn: ValidatedDefinition
    state: InstanceState


@dataclass(frozen=True)
class ConfirmationToken:
    token_hash: str
    user_id: UserId
    fingerprint: str
    expires_at: datetime
    used_at: datetime | None = None


@dataclass(frozen=True)
class AuditEntry:
    at: datetime
    actor_id: UserId
    tool: str
    target_type: Literal["process", "instance", "task"] | None
    target_id: str | None
    outcome: Literal["ok", "denied", "failed", "confirmation_required", "declined"]
    error_code: str | None = None
    detail: dict[str, Any] | None = None


class Store:
    """Owns the SQLite file. All datetimes in and out are timezone-aware UTC."""

    def __init__(self, path: Path) -> None:
        raise NotImplementedError

    def initialize(self) -> None:
        """Create tables and seed data in one transaction. Safe to run from five processes."""
        raise NotImplementedError

    def reset(self) -> None:
        """Drop everything and initialize again, without deleting the file other processes hold."""
        raise NotImplementedError

    @contextmanager
    def write(self) -> Iterator[Tx]:
        """BEGIN IMMEDIATE. Commits on normal exit, rolls back when the block raises."""
        raise NotImplementedError

    @contextmanager
    def preview(self) -> Iterator[Tx]:
        """BEGIN IMMEDIATE. Always rolls back."""
        raise NotImplementedError

    @contextmanager
    def read(self) -> Iterator[Tx]:
        raise NotImplementedError


def load_directory(tx: Tx) -> Directory:
    raise NotImplementedError


def load_process(tx: Tx, key: str) -> ProcessRecord:
    """Raises NOT_FOUND."""
    raise NotImplementedError


def insert_process(tx: Tx, definition: ProcessDefinition) -> VersionRecord:
    """New process with version 1 as a draft. Raises INVALID_STATE when the key exists."""
    raise NotImplementedError


def insert_draft(tx: Tx, definition: ProcessDefinition) -> VersionRecord:
    """Next version as a draft. Raises INVALID_STATE when a draft already exists."""
    raise NotImplementedError


def replace_draft(tx: Tx, definition: ProcessDefinition) -> VersionRecord:
    """Raises NOT_FOUND without a process, INVALID_STATE without a draft."""
    raise NotImplementedError


def publish_draft(tx: Tx, key: str) -> VersionRecord:
    """Draft becomes the current version, and the process takes its name.

    Raises NOT_FOUND without a process, INVALID_STATE without a draft.
    """
    raise NotImplementedError


def next_instance_id(tx: Tx) -> InstanceId:
    """`REQ-0001`, `REQ-0002`, ..."""
    raise NotImplementedError


def insert_instance(tx: Tx, version_id: int, state: InstanceState) -> None:
    raise NotImplementedError


def save_instance(tx: Tx, state: InstanceState) -> None:
    """Make the stored rows equal to `state`. The instance must exist."""
    raise NotImplementedError


def load_instance(tx: Tx, instance_id: InstanceId) -> InstanceRecord:
    """Raises NOT_FOUND."""
    raise NotImplementedError


def instance_of_task(tx: Tx, task_id: TaskId) -> InstanceId:
    """Raises NOT_FOUND."""
    raise NotImplementedError


def instances_awaiting(tx: Tx, user_id: UserId) -> list[InstanceId]:
    """Instances with a pending task that lists the user as a candidate, oldest first."""
    raise NotImplementedError


def insert_notifications(tx: Tx, instance_id: InstanceId, events: Iterable[Notified]) -> None:
    raise NotImplementedError


def insert_confirmation(tx: Tx, token: ConfirmationToken) -> None:
    raise NotImplementedError


def find_confirmation(tx: Tx, token_hash: str) -> ConfirmationToken | None:
    raise NotImplementedError


def mark_confirmation_used(tx: Tx, token_hash: str, at: datetime) -> None:
    raise NotImplementedError


def insert_audit(tx: Tx, entry: AuditEntry) -> None:
    raise NotImplementedError


def list_audit(tx: Tx) -> list[AuditEntry]:
    """Oldest first."""
    raise NotImplementedError
