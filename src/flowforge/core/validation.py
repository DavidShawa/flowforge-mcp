from enum import StrEnum

from pydantic import BaseModel

from flowforge.core.definition import ProcessDefinition, ValidatedDefinition
from flowforge.core.directory import Directory


class IssueCode(StrEnum):
    DUPLICATE_ID = "DUPLICATE_ID"
    DANGLING_FLOW = "DANGLING_FLOW"
    START_EVENT_COUNT = "START_EVENT_COUNT"
    NO_END_EVENT = "NO_END_EVENT"
    INVALID_FLOW_COUNT = "INVALID_FLOW_COUNT"
    UNREACHABLE_NODE = "UNREACHABLE_NODE"
    DEAD_END_NODE = "DEAD_END_NODE"
    CYCLE = "CYCLE"
    MISSING_DEFAULT_FLOW = "MISSING_DEFAULT_FLOW"
    MISSING_CONDITION = "MISSING_CONDITION"
    UNEXPECTED_CONDITION = "UNEXPECTED_CONDITION"
    UNKNOWN_FIELD = "UNKNOWN_FIELD"
    OPERATOR_TYPE_MISMATCH = "OPERATOR_TYPE_MISMATCH"
    UNKNOWN_ROLE = "UNKNOWN_ROLE"
    UNKNOWN_USER = "UNKNOWN_USER"
    MIXED_PARALLEL_GATEWAY = "MIXED_PARALLEL_GATEWAY"
    PARALLEL_JOIN_STARVED = "PARALLEL_JOIN_STARVED"
    PARALLEL_EXTRA_TOKEN = "PARALLEL_EXTRA_TOKEN"
    TOO_MANY_PATHS = "TOO_MANY_PATHS"


class Issue(BaseModel):
    code: IssueCode
    element_id: str | None
    message: str
    hint: str | None = None


def validate(defn: ProcessDefinition, directory: Directory) -> ValidatedDefinition | list[Issue]:
    raise NotImplementedError
