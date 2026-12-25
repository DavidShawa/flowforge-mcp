"""Who made a call, on either transport."""

from threading import Barrier
from typing import Any

import anyio
import anyio.to_thread
import pytest
from mcp import Client, types
from office import over_http, signed_in

from flowforge.__main__ import find_principal
from flowforge.calls import App, resolve_principal
from flowforge.core.directory import UserId
from flowforge.identity import FixedTokens
from flowforge.server import build_server
from flowforge.store import Store, list_audit

MODES = pytest.mark.parametrize("mode", ["auto", "legacy"])
TOKENS = {"token-of-dana": UserId("dana"), "token-of-maya": UserId("maya")}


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
    assert result.is_error and result.structured_content is None
    with store.read() as tx:
        assert list_audit(tx) == []
