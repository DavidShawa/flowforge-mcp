from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr

Scalar = StrictBool | StrictInt | StrictFloat | StrictStr


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FormField(Model):
    name: str = Field(min_length=1)
    type: Literal["string", "number", "boolean", "date", "enum"]
    required: bool = True
    options: list[str] | None = Field(None, description="Allowed values. Only for type enum.")


class Condition(Model):
    field: str
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte", "in"]
    value: Scalar | list[Scalar] = Field(description="A list only when op is 'in'.")


class ApplicantManager(Model):
    kind: Literal["applicant_manager"]


class RoleRule(Model):
    kind: Literal["role"]
    role: str


class UserRule(Model):
    kind: Literal["user"]
    user_id: str


AssigneeRule = Annotated[ApplicantManager | RoleRule | UserRule, Field(discriminator="kind")]


class StartEvent(Model):
    type: Literal["startEvent"]
    id: str
    name: str


class UserTask(Model):
    type: Literal["userTask"]
    id: str
    name: str
    assignee: AssigneeRule


class ExclusiveGateway(Model):
    type: Literal["exclusiveGateway"]
    id: str
    name: str
    default_flow: str = Field(description="Id of the outgoing flow taken when no condition holds.")


class ParallelGateway(Model):
    """One incoming and many outgoing flows is a fork. Many incoming and one outgoing is a join."""

    type: Literal["parallelGateway"]
    id: str
    name: str


class SendTask(Model):
    type: Literal["sendTask"]
    id: str
    name: str
    recipients: AssigneeRule


class EndEvent(Model):
    type: Literal["endEvent"]
    id: str
    name: str


Node = Annotated[
    StartEvent | UserTask | ExclusiveGateway | ParallelGateway | SendTask | EndEvent,
    Field(discriminator="type"),
]


class SequenceFlow(Model):
    id: str
    source: str
    target: str
    condition: Condition | None = None


class ProcessDefinition(Model):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    name: str = Field(min_length=1)
    form_fields: list[FormField]
    nodes: list[Node]
    flows: list[SequenceFlow]


@dataclass(frozen=True)
class ValidatedDefinition:
    """A definition the engine may run without re-checking it.

    Built in two places only: `validation.validate()`, and `store` when it reads a published
    version, where being published is the proof.
    """

    definition: ProcessDefinition

    @cached_property
    def nodes(self) -> Mapping[str, Node]:
        return {node.id: node for node in self.definition.nodes}

    @cached_property
    def outgoing(self) -> Mapping[str, tuple[SequenceFlow, ...]]:
        """Flows by source node, in definition order."""
        flows = self.definition.flows
        return {n: tuple(f for f in flows if f.source == n) for n in self.nodes}

    @cached_property
    def incoming(self) -> Mapping[str, tuple[SequenceFlow, ...]]:
        flows = self.definition.flows
        return {n: tuple(f for f in flows if f.target == n) for n in self.nodes}


def parse_definition(raw: Mapping[str, Any]) -> ProcessDefinition:
    """Parse untrusted JSON. Raises INVALID_INPUT with `details.issues` of `{path, message}`."""
    raise NotImplementedError
