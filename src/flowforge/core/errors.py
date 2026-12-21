from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    PERMISSION_DENIED = "PERMISSION_DENIED"
    NOT_ASSIGNEE = "NOT_ASSIGNEE"
    NOT_FOUND = "NOT_FOUND"
    INVALID_INPUT = "INVALID_INPUT"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    INVALID_STATE = "INVALID_STATE"
    NO_ASSIGNEE = "NO_ASSIGNEE"
    CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"
    CONFIRMATION_DECLINED = "CONFIRMATION_DECLINED"
    CONFIRMATION_INVALID = "CONFIRMATION_INVALID"


class DomainError(Exception):
    """The only exception core and use cases raise on purpose. `details` must be JSON-safe."""

    def __init__(
        self, code: ErrorCode, message: str, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
