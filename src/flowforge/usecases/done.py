"""What a use case hands back: a result for the caller, and what the audit row needs."""

from dataclasses import dataclass, field
from typing import Generic, TypeVar

from pydantic import BaseModel

from flowforge.audit_detail import AuditDetail
from flowforge.store import TargetType

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class Done(Generic[T]):
    """A result plus what the audit row needs."""

    data: T
    target_type: TargetType | None = None
    target_id: str | None = None
    detail: AuditDetail = field(default_factory=AuditDetail)
