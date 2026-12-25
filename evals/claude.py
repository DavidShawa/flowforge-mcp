"""A model behind the Anthropic Messages API. The only file that knows it.

Needs the optional group `evals`, which has the anthropic package.
"""

from collections.abc import Iterable, Sequence
from typing import Any

from mcp.types import Tool

from evals.conversation import (
    Conversation,
    Message,
    ModelUnavailable,
    ToolCall,
    Turn,
    UserSays,
)

MOST_TOKENS = 16_000  # of one turn, thinking included
EFFORTS = ("low", "medium", "high", "xhigh", "max")


class Claude:
    def __init__(self, client: Any, model: str, effort: str) -> None:
        self._client, self._model, self._effort = client, model, effort

    async def next_turn(self, conversation: Conversation, tools: Sequence[Tool]) -> Turn:
        """No other model steps in when this one refuses, because it would be judged in its name."""
        import anthropic

        try:
            response = await self._client.messages.create(
                model=self._model,
                max_tokens=MOST_TOKENS,
                output_config={"effort": self._effort},
                cache_control={"type": "ephemeral"},
                system=conversation.instructions,
                tools=[
                    {
                        "name": tool.name,
                        "description": tool.description or "",
                        "input_schema": tool.input_schema,
                    }
                    for tool in tools
                ],
                messages=as_messages(conversation.messages),
            )
        except anthropic.APIError as error:
            raise ModelUnavailable(f"{type(error).__name__}: {error}") from error
        return as_turn(response)


def connect(key: str, model: str, effort: str) -> Claude:
    try:
        import anthropic
    except ImportError as error:
        raise ModelUnavailable(
            "The anthropic package is missing. Add --group evals after uv run."
        ) from error
    return Claude(anthropic.AsyncAnthropic(api_key=key), model, effort)


def as_messages(messages: Iterable[Message]) -> list[dict[str, Any]]:
    """A turn goes back exactly as it came, because its thinking belongs to it."""
    sent: list[dict[str, Any]] = []
    for message in messages:
        match message:
            case UserSays(text):
                sent.append({"role": "user", "content": text})
            case Turn():
                sent.append({"role": "assistant", "content": message.raw})
            case _:
                results = [
                    {
                        "type": "tool_result",
                        "tool_use_id": answer.call_id,
                        "content": answer.text,
                        "is_error": answer.is_error,
                    }
                    for answer in message.answers
                ]
                sent.append({"role": "user", "content": results})
    return sent


def as_turn(response: Any) -> Turn:
    """Calls count only when the model stopped to make them. Otherwise they can be cut off."""
    usage = response.usage
    reason = response.stop_reason
    return Turn(
        text="\n".join(block.text for block in response.content if block.type == "text"),
        calls=tuple(
            ToolCall(block.id, block.name, dict(block.input))
            for block in response.content
            if block.type == "tool_use" and reason == "tool_use"
        ),
        broken_off=None if reason in ("end_turn", "tool_use") else str(reason),
        input_tokens=usage.input_tokens
        + (usage.cache_read_input_tokens or 0)
        + (usage.cache_creation_input_tokens or 0),
        output_tokens=usage.output_tokens,
        raw=response.content,
    )
