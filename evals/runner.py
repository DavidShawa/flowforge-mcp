"""Runs one task: a server on a database of its own, an MCP client, the model, and the user."""

import json
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.types import TextContent, TextResourceContents, Tool

from bench.callers import serving
from bench.dataset import Dataset
from evals.conversation import (
    Conversation,
    Model,
    ModelUnavailable,
    ToolAnswer,
    ToolAnswers,
    ToolCall,
    UserSays,
)
from evals.scoring import Facts, UserAnswer, calls_after, failures, problems_of, snapshot
from evals.tasks import ProcessEnd, Task
from evals.world import furnish
from flowforge.store import Store, newest_audit_id

MOST_TURNS = 40
YES = "Yes, I agree to that."
NO = "No, do not do that. Leave everything as it is."

CLIENT_INSTRUCTIONS = """
You help the user of a chat client. The client is connected to the server that is described below,
and it acts for this user. The user sees only the text that you write, and not what a tool answers.
"""

# The model of a real client gets at the resources in some way like this. The names are common ones.
RESOURCE_TOOLS = (
    Tool(
        name="list_resources",
        description="List the resources of the connected server, and the templates for the "
        "addresses of more.",
        input_schema={"type": "object", "properties": {}},
    ),
    Tool(
        name="read_resource",
        description="Read a resource of the connected server.",
        input_schema={
            "type": "object",
            "properties": {"uri": {"type": "string", "description": "Its address."}},
            "required": ["uri"],
        },
    ),
)


@dataclass(frozen=True)
class Result:
    task: str
    failed: dict[str, str]  # what was wrong, by the name of the check
    calls: int  # that the model made
    calls_audited: int  # A call with an argument of the wrong type never reaches the audit log.
    bytes_read: int  # of the answers to the audited calls
    turns: int
    input_tokens: int
    output_tokens: int

    @property
    def passed(self) -> bool:
        return not self.failed


async def run_task(task: Task, model: Model) -> Result:
    """The server is stopped and its database deleted when this ends, however it ends."""
    with tempfile.TemporaryDirectory(prefix="flowforge-eval-") as directory:
        place = Dataset(Path(directory))
        store = place.store()
        furnish(store, crowded=task.crowded)
        before = snapshot(store)
        with store.read() as tx:
            start = newest_audit_id(tx)
        with serving(place, [task.user], FLOWFORGE_CONFIRM="token") as server:
            headers = {"Authorization": f"Bearer {server.tokens[task.user]}"}
            async with create_mcp_http_client(headers=headers) as http:
                async with Client(streamable_http_client(server.url, http_client=http)) as client:
                    talk = _Talk(task, model, client, store)
                    unfinished = await talk.go_on_to_the_end()
        if talk.unavailable:
            raise talk.unavailable
        turns = talk.conversation.turns
        calls = calls_after(store, start, task.user)
        facts = Facts(
            before=before,
            after=snapshot(store),
            calls=calls,
            user_answers=talk.user_answers,
            last_text=turns[-1].text,
            unfinished=unfinished,
            problems=problems_of(store, task.end) if isinstance(task.end, ProcessEnd) else (),
        )
        return Result(
            task=task.name,
            failed=failures(task, facts),
            calls=sum(len(turn.calls) for turn in turns),
            calls_audited=len(calls),
            bytes_read=sum(call.result_bytes for call in calls),
            turns=len(turns),
            input_tokens=sum(turn.input_tokens for turn in turns),
            output_tokens=sum(turn.output_tokens for turn in turns),
        )


class _Talk:
    def __init__(self, task: Task, model: Model, client: Client, store: Store) -> None:
        self._task, self._model, self._client, self._store = task, model, client, store
        self._summary_is_open = False  # the server asked for a confirmation, and the user has not
        self._left_to_say = list(task.then_says)
        self.user_answers: list[UserAnswer] = []
        # Raised only once the connection is closed, which would wrap it in groups.
        self.unavailable: ModelUnavailable | None = None
        self.conversation = Conversation(f"{CLIENT_INSTRUCTIONS}\n{client.instructions}".strip())

    async def go_on_to_the_end(self) -> str | None:
        """Why the model did not come to an end by itself, or None if it did."""
        tools = [*(await self._client.list_tools()).tools, *RESOURCE_TOOLS]
        messages = self.conversation.messages
        messages.append(UserSays(self._task.says))
        for _ in range(MOST_TURNS):
            try:
                turn = await self._model.next_turn(self.conversation, tools)
            except ModelUnavailable as error:
                self.unavailable = error
                return str(error)
            messages.append(turn)
            if turn.broken_off:
                return f"the model broke off: {turn.broken_off}"
            if turn.calls:
                messages.append(ToolAnswers(tuple([await self._call(one) for one in turn.calls])))
            elif said := self._user_reply():
                messages.append(UserSays(said))
            else:
                return None
        return f"still not done after {MOST_TURNS} turns"

    def _user_reply(self) -> str | None:
        if self._summary_is_open:
            self._summary_is_open = False
            question = self._task.question
            agrees = question is not None and question.agrees
            with self._store.read() as tx:
                self.user_answers.append(UserAnswer(newest_audit_id(tx), agrees))
            return YES if agrees else NO
        return self._left_to_say.pop(0) if self._left_to_say else None

    async def _call(self, call: ToolCall) -> ToolAnswer:
        """What the server refuses goes to the model, as in any client."""
        special: dict[str, Callable[..., Any]] = {
            "list_resources": self._list_resources,
            "read_resource": self._read_resource,
        }
        try:
            if call.name in special:
                return ToolAnswer(call.id, await special[call.name](**call.arguments), False)
            result = await self._client.call_tool(call.name, call.arguments)
        except (MCPError, TypeError) as error:  # TypeError: the wrong arguments for a special one
            return ToolAnswer(call.id, str(error), True)
        text = "\n".join(part.text for part in result.content if isinstance(part, TextContent))
        self._note_a_question(call, result.structured_content)
        return ToolAnswer(call.id, text, bool(result.is_error))

    def _note_a_question(self, call: ToolCall, envelope: Any) -> None:
        code = ((envelope or {}).get("error") or {}).get("code")
        if code == "CONFIRMATION_REQUIRED":
            self._summary_is_open = True
        elif call.arguments.get("confirmation_token"):
            self._summary_is_open = False

    async def _list_resources(self) -> str:
        fixed = (await self._client.list_resources()).resources
        templates = (await self._client.list_resource_templates()).resource_templates
        return json.dumps(
            [
                {"uri": str(one.uri), "title": one.title, "description": one.description}
                for one in fixed
            ]
            + [
                {"uri": one.uri_template, "title": one.title, "description": one.description}
                for one in templates
            ]
        )

    async def _read_resource(self, uri: str) -> str:
        contents = (await self._client.read_resource(uri)).contents
        return "\n".join(part.text for part in contents if isinstance(part, TextResourceContents))
