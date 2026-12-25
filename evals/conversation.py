"""What passes between the user, the model and the server, and the one thing a model has to do."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from mcp.types import Tool


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolAnswer:
    call_id: str
    text: str
    is_error: bool


@dataclass(frozen=True)
class UserSays:
    text: str


@dataclass(frozen=True)
class Turn:
    """Of the assistant. Without calls, it is the user's turn to speak."""

    text: str = ""
    calls: tuple[ToolCall, ...] = ()
    broken_off: str | None = None  # why the model could not finish it, such as "refusal"
    input_tokens: int = 0
    output_tokens: int = 0
    raw: Any = None  # whatever the driver needs to send the turn back unchanged


@dataclass(frozen=True)
class ToolAnswers:
    """One for each call of the turn before."""

    answers: tuple[ToolAnswer, ...]


Message = UserSays | Turn | ToolAnswers


@dataclass
class Conversation:
    instructions: str
    messages: list[Message] = field(default_factory=list)  # only ever added to

    @property
    def turns(self) -> list[Turn]:
        return [message for message in self.messages if isinstance(message, Turn)]


class Model(Protocol):
    async def next_turn(self, conversation: Conversation, tools: Sequence[Tool]) -> Turn: ...


class ModelUnavailable(Exception):
    """The model could not be asked, so nothing can be said about how it does."""
