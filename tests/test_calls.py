"""What the protocol says about a call: whether it failed, and who made it."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any

import anyio
import anyio.to_thread
import pytest
from definitions import PURCHASE
from mcp import Client, types
from office import Office, over_http, signed_in

from flowforge.__main__ import find_principal
from flowforge.calls import App, resolve_principal
from flowforge.core.directory import UserId
from flowforge.identity import FixedTokens
from flowforge.server import build_server
from flowforge.store import Store, list_audit

NOON = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
MODES = pytest.mark.parametrize("mode", ["auto", "legacy"])
TOKENS = {"token-of-dana": UserId("dana"), "token-of-maya": UserId("maya")}


# --- Whether it failed ---


class Desk:
    """One user at one client, with a clock that the test can move."""

    def __init__(self, client: Client, clock: list[datetime]) -> None:
        self.client, self.clock = client, clock

    async def call(self, tool: str, **arguments: Any) -> tuple[bool, dict[str, Any]]:
        result = await self.client.call_tool(tool, arguments)
        envelope = result.structured_content
        assert envelope is not None and set(envelope) == {"ok", "data", "error"}
        [text] = result.content
        assert isinstance(text, types.TextContent)
        assert json.loads(text.text) == envelope
        return result.is_error, envelope


@asynccontextmanager
async def desk(store: Store, user: str, transport: str, mode: Any) -> AsyncIterator[Desk]:
    clock = [NOON]
    if transport == "in process":
        app = App(store, find_principal(store, UserId(user)), lambda: clock[0])
        async with Client(build_server(app), mode=mode) as client:
            yield Desk(client, clock)
    else:
        app = App(store, FixedTokens(TOKENS), lambda: clock[0])
        with over_http(build_server(app)) as url:
            async with signed_in(url, f"token-of-{user}", mode=mode) as client:
                yield Desk(client, clock)


@pytest.fixture
def waiting(office: Office) -> Store:
    """REQ-0001 by dana waits for maya."""
    office.buy()
    return office.store


@pytest.mark.anyio
@MODES
@pytest.mark.parametrize("transport", ["in process", "http"])
async def test_a_failed_call_is_an_error_in_the_protocol_and_a_question_is_not(
    waiting: Store, transport: str, mode: str
) -> None:
    async with desk(waiting, "maya", transport, mode) as maya:

        async def outcome(tool: str, **arguments: Any) -> tuple[bool, str | None]:
            is_error, envelope = await maya.call(tool, **arguments)
            return is_error, envelope["error"] and envelope["error"]["code"]

        _, pending = await maya.call("list_pending_approvals")
        task = {"task_id": pending["data"]["items"][0]["task_id"]}
        assert await outcome("get_instance", instance_id="REQ-0001") == (False, None)

        assert await outcome("publish_process", process_key=PURCHASE) == (True, "PERMISSION_DENIED")
        wrong_form = {"process_key": PURCHASE, "form": {"amount": "many"}}
        assert await outcome("start_process_instance", **wrong_form) == (True, "INVALID_INPUT")
        assert await outcome("get_instance", instance_id="REQ-9999") == (True, "NOT_FOUND")

        is_error, required = await maya.call("approve_request", **task)
        assert (is_error, required["ok"]) == (False, False)
        assert required["error"]["code"] == "CONFIRMATION_REQUIRED"

        guess = {"confirmation_token": "cf_guess"}
        assert await outcome("approve_request", **task, **guess) == (True, "CONFIRMATION_INVALID")
        token = {"confirmation_token": required["error"]["details"]["confirmation_token"]}
        maya.clock[0] = NOON + timedelta(minutes=11)
        assert await outcome("approve_request", **task, **token) == (True, "CONFIRMATION_INVALID")
        maya.clock[0] = NOON
        assert await outcome("approve_request", **task, **token) == (False, None)


@pytest.mark.anyio
@MODES
async def test_saying_no_to_the_question_is_an_error(waiting: Store, mode: Any) -> None:
    async def say_no(_context: Any, _params: types.ElicitRequestParams) -> types.ElicitResult:
        return types.ElicitResult(action="decline")

    server = build_server(App(waiting, find_principal(waiting, UserId("maya"))))
    async with Client(server, mode=mode, elicitation_callback=say_no) as client:
        result = await client.call_tool("approve_request", {"task_id": "REQ-0001-T2"})
    assert result.structured_content is not None
    assert result.structured_content["error"]["code"] == "CONFIRMATION_DECLINED"
    assert result.is_error


# --- Who made it ---


def test_on_stdio_the_caller_is_the_user_of_the_process(store: Store) -> None:
    dana = find_principal(store, UserId("dana"))
    assert resolve_principal(App(store, dana)) == dana


@pytest.mark.anyio
@MODES
async def test_over_http_a_handler_without_a_context_knows_its_own_caller(
    store: Store, mode: Any
) -> None:
    app = App(store, FixedTokens(TOKENS))
    server = build_server(app)
    # Each handler looks at its caller only when the requests of both users are being served.
    both_are_here = Barrier(2, timeout=10)

    @server.resource("test://caller")
    def caller() -> str:
        both_are_here.wait()
        return resolve_principal(app).user_id

    @server.completion()
    async def complete(*_: Any) -> types.Completion:
        await anyio.to_thread.run_sync(both_are_here.wait)
        return types.Completion(values=[resolve_principal(app).user_id])

    seen: dict[str, list[str]] = {}

    async def ask(url: str, user: str) -> None:
        async with signed_in(url, f"token-of-{user}", mode=mode) as client:
            [content] = (await client.read_resource("test://caller")).contents
            assert isinstance(content, types.TextResourceContents)
            prompt = types.PromptReference(type="ref/prompt", name="any")
            completed = await client.complete(prompt, {"name": "any", "value": ""})
            seen[user] = [content.text, *completed.completion.values]

    with over_http(server) as url:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(ask, url, "dana")
            tasks.start_soon(ask, url, "maya")

    assert seen == {"dana": ["dana", "dana"], "maya": ["maya", "maya"]}


@pytest.mark.anyio
@MODES
async def test_without_a_caller_nothing_is_served(store: Store, mode: Any) -> None:
    app = App(store, FixedTokens(TOKENS))
    with pytest.raises(RuntimeError, match="without a verified token"):
        resolve_principal(app)

    async with Client(build_server(app), mode=mode) as client:  # past the check of the token
        result = await client.call_tool("get_definition_schema", {})
    assert result.is_error and result.structured_content is not None
    assert result.structured_content["data"] is None
    assert result.structured_content["error"]["code"] == "INTERNAL_ERROR"
    with store.read() as tx:
        assert list_audit(tx) == []
