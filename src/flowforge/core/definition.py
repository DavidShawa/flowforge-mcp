import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    ValidationInfo,
    field_validator,
)

from flowforge.core.errors import DomainError, ErrorCode

MAX_NODES = 200
MAX_FLOWS = 400
MAX_FORM_FIELDS = 100
MAX_CHOICES = 100  # options of a field, and values of an `in` condition
MAX_TEXT_LENGTH = 100
MAX_REPORTED = 100

SUBMITTED = "submitted"  # validation context of a definition that is not stored yet

VersionStatus = Literal["draft", "published"]
Completion = Literal["any", "all"]
Resubmission = Literal["continue", "reroute"]

Scalar = StrictBool | StrictInt | StrictFloat | StrictStr
Text = Annotated[str, Field(max_length=MAX_TEXT_LENGTH)]
Operand = (
    StrictBool | StrictInt | StrictFloat | Annotated[StrictStr, Field(max_length=MAX_TEXT_LENGTH)]
)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def is_number(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, int) and not isinstance(value, bool)


class FormField(Model):
    name: Text = Field(min_length=1)
    type: Literal["string", "number", "boolean", "date", "enum"]
    required: bool = True
    options: Annotated[list[Text], Field(max_length=MAX_CHOICES)] | None = Field(
        None, validate_default=True, description="Allowed values. Only for type enum."
    )
    min: StrictInt | StrictFloat | None = Field(
        None, description="Smallest accepted value, itself included. Only for type number."
    )

    @field_validator("options")
    @classmethod
    def _options_only_for_enum(
        cls, options: list[str] | None, info: ValidationInfo
    ) -> list[str] | None:
        match info.data.get("type"):
            case None:  # the type itself is invalid and already reported
                pass
            case "enum":
                if not options:
                    raise ValueError("a field of type 'enum' needs at least one option")
            case other:
                if options is not None:
                    raise ValueError(f"only type 'enum' takes options, this field is '{other}'")
        return options

    @field_validator("min", mode="before")
    @classmethod
    def _min_only_for_number(cls, minimum: Any, info: ValidationInfo) -> Any:
        # Runs before the type check, because Pydantic reports one error per member of the union.
        if minimum is None:
            return None
        if not is_number(minimum):
            raise ValueError("must be a finite number")
        type_ = info.data.get("type")
        if type_ not in (None, "number"):  # None: the type is invalid and already reported
            raise ValueError(f"only type 'number' takes a min, this field is '{type_}'. Remove min")
        return minimum


class Condition(Model):
    field: Text
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte", "in"]
    value: Operand | Annotated[list[Operand], Field(max_length=MAX_CHOICES)] = Field(
        description="A list only when op is 'in'."
    )

    @field_validator("value", mode="before")
    @classmethod
    def _scalar_or_list_of_scalars(cls, value: Any, info: ValidationInfo) -> Any:
        # Without this, Pydantic reports one error per member of the union.
        items = value if isinstance(value, list) else [value]
        if not all(isinstance(item, bool | int | float | str) for item in items):
            raise ValueError("must be a string, number or boolean, or a list of those")
        if len(items) > MAX_CHOICES:
            raise ValueError(f"at most {MAX_CHOICES} values, not {len(items)}")
        if any(isinstance(item, str) and len(item) > MAX_TEXT_LENGTH for item in items):
            raise ValueError(f"at most {MAX_TEXT_LENGTH} characters in a string")
        # A draft from before this rule has to stay readable, or nobody could replace it.
        endless = [item for item in items if isinstance(item, float) and not math.isfinite(item)]
        if endless and info.context == SUBMITTED:
            raise ValueError(f"numbers must be finite, and {endless[0]} is not")
        return value

    @field_validator("value")
    @classmethod
    def _list_only_for_in(
        cls, value: Scalar | list[Scalar], info: ValidationInfo
    ) -> Scalar | list[Scalar]:
        op = info.data.get("op")
        if op is not None and (op == "in") != isinstance(value, list):
            wanted = "a list" if op == "in" else "a single value"
            raise ValueError(f"operator '{op}' needs {wanted}")
        return value


class Applicant(Model):
    kind: Literal["applicant"]


class ApplicantManager(Model):
    kind: Literal["applicant_manager"]


class RoleRule(Model):
    kind: Literal["role"]
    role: Text


class UserRule(Model):
    kind: Literal["user"]
    user_id: Text


AssigneeRule = Annotated[ApplicantManager | RoleRule | UserRule, Field(discriminator="kind")]
# Applicants can be told about their request, but they never approve it.
RecipientRule = Annotated[
    Applicant | ApplicantManager | RoleRule | UserRule, Field(discriminator="kind")
]


class StartEvent(Model):
    type: Literal["startEvent"]
    id: Text
    name: Text


class UserTask(Model):
    type: Literal["userTask"]
    id: Text
    name: Text
    assignee: AssigneeRule
    completion: Completion = Field(
        default="any",
        description="How many of the people named by the assignee have to approve. 'any': one of "
        "them is enough. 'all': every one of them has to.",
    )


class ExclusiveGateway(Model):
    type: Literal["exclusiveGateway"]
    id: Text
    name: Text
    default_flow: Text = Field(description="Id of the outgoing flow taken when no condition holds.")


class ParallelGateway(Model):
    """One incoming and many outgoing flows is a fork. Many incoming and one outgoing is a join."""

    type: Literal["parallelGateway"]
    id: Text
    name: Text


class SendTask(Model):
    """Notifies its recipients and waits for nobody. A request that starts again, see resubmission,
    notifies them again when it passes this step again, because its form has changed."""

    type: Literal["sendTask"]
    id: Text
    name: Text
    recipients: RecipientRule


class EndEvent(Model):
    type: Literal["endEvent"]
    id: Text
    name: Text


Node = Annotated[
    StartEvent | UserTask | ExclusiveGateway | ParallelGateway | SendTask | EndEvent,
    Field(discriminator="type"),
]


class SequenceFlow(Model):
    id: Text
    source: Text
    target: Text
    condition: Condition | None = None


class ProcessDefinition(Model):
    # Otherwise JSON turns a number that is not finite into null, which cannot be read back.
    model_config = ConfigDict(ser_json_inf_nan="constants")

    key: Text = Field(pattern=r"^[a-z][a-z0-9_]*$")
    name: Text = Field(min_length=1)
    # Left out when it is the default, so that a definition from before it keeps its hash.
    resubmission: Resubmission = Field(
        default="continue",
        exclude_if=lambda setting: setting == "continue",
        description="What happens when a rejected request comes back with another value in a field "
        "that a condition reads. 'reroute' is recommended: the request starts again from the start "
        "event on the path that its new values choose, and every approval on that path is asked "
        "again. 'continue': it goes on where it was rejected, and gateways already passed are not "
        "decided again, so a step that the new value needs can be left out. Other changes to the "
        "form never start it again.",
    )
    form_fields: list[FormField] = Field(max_length=MAX_FORM_FIELDS)
    nodes: list[Node] = Field(max_length=MAX_NODES)
    flows: list[SequenceFlow] = Field(max_length=MAX_FLOWS)

    @field_validator("form_fields")
    @classmethod
    def _unique_field_names(cls, fields: list[FormField]) -> list[FormField]:
        counts = Counter(field.name for field in fields)
        repeated = [name for name, count in counts.items() if count > 1]
        if repeated:
            raise ValueError(f"field names must be unique, repeated: {', '.join(repeated)}")
        return fields

    @property
    def routing_fields(self) -> list[str]:
        """The form fields that decide the path, because a condition reads them."""
        return list(dict.fromkeys(flow.condition.field for flow in self.flows if flow.condition))


@dataclass(frozen=True)
class ValidatedDefinition:
    """A definition the engine may run without re-checking it.

    Only two functions build one: `validation.validate()`, and `store.published_definition()` for
    a version that passed when it was published.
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
    try:
        return ProcessDefinition.model_validate(raw, context=SUBMITTED)
    except ValidationError as error:
        count = error.error_count()
        issues = [
            {
                "path": _input_path(e["loc"], e.get("ctx", {}).get("discriminator")),
                "message": e["msg"].removeprefix("Value error, "),
            }
            for e in error.errors()[:MAX_REPORTED]
        ]
    raise DomainError(
        ErrorCode.INVALID_INPUT,
        f"The process definition is malformed in {count} place(s)."
        + (f" The first {MAX_REPORTED} are listed." if count > MAX_REPORTED else ""),
        {"issues": issues},
    )


def _input_path(loc: tuple[int | str, ...], discriminator: str | None) -> list[int | str]:
    """Where in the input an error is. Pydantic adds the chosen union tag to `loc`, and stops one
    level short when the tag itself is wrong."""
    match loc:
        case ("nodes", index, _, "assignee" | "recipients" as rule, _, *rest):
            path = ["nodes", index, rule, *rest]
        case ("nodes", index, _, *rest):
            path = ["nodes", index, *rest]
        case _:
            path = [*loc]
    if discriminator:
        path.append(discriminator.strip("'"))
    return path
