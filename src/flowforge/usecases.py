"""One function per tool. Each runs inside the caller's transaction and never commits."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel

from flowforge.core.definition import ProcessDefinition, Scalar
from flowforge.core.directory import Principal
from flowforge.core.validation import Issue
from flowforge.store import Tx


class ValidationReport(BaseModel):
    valid: bool
    issues: list[Issue]


class DraftView(BaseModel):
    process_key: str
    name: str
    version_no: int
    validation: ValidationReport


class VersionView(BaseModel):
    version_no: int
    status: Literal["draft", "published"]
    outline: list[str]  # one readable line per flow, conditions included
    definition: ProcessDefinition


class ProcessView(BaseModel):
    key: str
    name: str
    current: VersionView | None
    draft: VersionView | None  # only admins see drafts


class PublishView(BaseModel):
    process_key: str
    name: str
    version_no: int
    replaces_version: int | None
    outline: list[str]
    definition_sha256: str  # ties a confirmation to the exact definition


class DefinitionSchemaView(BaseModel):
    json_schema: dict[str, Any]
    example: ProcessDefinition
    roles: list[str]


class NodeRef(BaseModel):
    node_id: str
    name: str


class TaskView(BaseModel):
    task_id: str
    node_id: str
    node_name: str
    round: int
    status: Literal["pending", "approved", "rejected", "cancelled"]
    candidates: list[str]
    acted_by: str | None
    comment: str | None


class InstanceView(BaseModel):
    instance_id: str
    process_key: str
    process_name: str
    version_no: int
    applicant_id: str
    applicant_name: str
    status: Literal["running", "returned", "completed"]
    form: dict[str, Scalar]
    current_nodes: list[NodeRef]
    tasks: list[TaskView]


class PendingApproval(BaseModel):
    task_id: str
    node_name: str
    instance_id: str
    process_name: str
    applicant_name: str
    form: dict[str, Scalar]


class PendingApprovals(BaseModel):
    items: list[PendingApproval]


class ApprovalView(BaseModel):
    task_id: str
    node_name: str
    comment: str | None
    notified: list[str]
    instance: InstanceView


T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class Done(Generic[T]):
    """A result plus what the audit row needs. `detail` must be JSON-safe."""

    data: T
    target_type: Literal["process", "instance", "task"] | None = None
    target_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


def create_process(tx: Tx, principal: Principal, definition: Mapping[str, Any]) -> Done[DraftView]:
    """Malformed JSON is INVALID_INPUT. A well-formed but invalid draft is saved and reported."""
    raise NotImplementedError


def update_process_draft(
    tx: Tx, principal: Principal, process_key: str, definition: Mapping[str, Any]
) -> Done[DraftView]:
    """The key inside the definition must equal `process_key`."""
    raise NotImplementedError


def validate_process(tx: Tx, principal: Principal, process_key: str) -> Done[ValidationReport]:
    """Validates the draft."""
    raise NotImplementedError


def publish_process(tx: Tx, principal: Principal, process_key: str) -> Done[PublishView]:
    """VALIDATION_FAILED carries `details.issues`."""
    raise NotImplementedError


def create_draft_from_published(tx: Tx, principal: Principal, process_key: str) -> Done[DraftView]:
    raise NotImplementedError


def get_process(tx: Tx, principal: Principal, process_key: str) -> Done[ProcessView]:
    """A process that has only a draft is NOT_FOUND for anyone but an admin."""
    raise NotImplementedError


def get_definition_schema(tx: Tx, principal: Principal) -> Done[DefinitionSchemaView]:
    raise NotImplementedError


def start_process_instance(
    tx: Tx, principal: Principal, process_key: str, form: Mapping[str, Any]
) -> Done[InstanceView]:
    raise NotImplementedError


def list_pending_approvals(tx: Tx, principal: Principal) -> Done[PendingApprovals]:
    raise NotImplementedError


def approve_request(
    tx: Tx, principal: Principal, task_id: str, comment: str | None = None
) -> Done[ApprovalView]:
    raise NotImplementedError


def get_instance(tx: Tx, principal: Principal, instance_id: str) -> Done[InstanceView]:
    """Visible to the applicant, anyone who has or had a task on it, and admins.

    Everyone else gets NOT_FOUND, so ids cannot be probed.
    """
    raise NotImplementedError
