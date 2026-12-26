"""What a client gets as a prompt, and that it holds no more than the user may read."""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from databases import held
from definitions import PURCHASE
from mcp import Client, MCPError, types
from office import Office
from test_resources import (
    ADMIN,
    APPLICANT,
    APPROVER,
    INBOX,
    MODES,
    READERS,
    REQUEST,
    SCHEMA,
    TIMELINE,
    TRANSPORTS,
    UNRELATED,
    USERS,
    audit,
    clients,
    execute,
    filled,
    read,
)

from flowforge.store import Store

__all__ = ["filled"]  # a fixture

pytestmark = pytest.mark.anyio

ARGUMENTS: dict[str, dict[str, str]] = {
    "design_process": {"goal": "Travel requests. {The manager} approves."},
    "review_inbox": {},
    "explain_request": {"instance_id": "REQ-0001"},
}


async def render(client: Client, name: str, **changed: str) -> tuple[str, dict[str, Any]]:
    """The text, and the data behind it by URI."""
    result = await client.get_prompt(name, ARGUMENTS[name] | changed)
    text, *others = [message.content for message in result.messages]
    assert {message.role for message in result.messages} == {"user"}
    assert isinstance(text, types.TextContent)
    data = {}
    for other in others:
        assert isinstance(other, types.EmbeddedResource)
        assert isinstance(other.resource, types.TextResourceContents)
        assert other.resource.mime_type == "application/json"
        data[str(other.resource.uri)] = json.loads(other.resource.text)
    return text.text, data


async def refusal(client: Client, name: str, **changed: str) -> types.ErrorData:
    with pytest.raises(MCPError) as caught:
        await client.get_prompt(name, ARGUMENTS[name] | changed)
    return caught.value.error


@TRANSPORTS
@MODES
async def test_every_prompt_is_listed_with_its_arguments(
    store: Store, transport: str, mode: str
) -> None:
    async with clients(store, transport, mode, ("dana",)) as one:
        prompts = (await one["dana"].list_prompts()).prompts
    assert {
        prompt.name: {argument.name for argument in prompt.arguments or []} for prompt in prompts
    } == {name: arguments.keys() for name, arguments in ARGUMENTS.items()}
    for prompt in prompts:
        assert prompt.title and prompt.description and "\n    " not in prompt.description
        assert all(
            argument.required and argument.description for argument in prompt.arguments or []
        )


@TRANSPORTS
@MODES
async def test_a_prompt_shows_what_the_user_may_read_and_leaves_the_same_rows(
    filled: Office, transport: str, mode: str
) -> None:
    async with clients(filled.store, transport, mode) as desk:
        for user, client in desk.items():
            before = len(audit(filled.store))
            _, inbox = await render(client, "review_inbox")
            [uri] = inbox
            assert uri == INBOX.replace("maya", user)
            assert len(inbox[uri]["items"]) == (1 if user == APPROVER else 0)
            [row] = audit(filled.store)[before:]
            assert (row.actor_id, row.tool, row.outcome) == (user, "list_pending_approvals", "ok")
            assert row.detail == {"resource": uri, "prompt": "review_inbox"}

            before = len(audit(filled.store))
            if user in READERS[REQUEST]:
                _, shown = await render(client, "explain_request")
                assert shown.keys() == {REQUEST, TIMELINE}
                rows = audit(filled.store)[before:]
                assert [(row.tool, row.outcome, row.detail) for row in rows] == [
                    ("get_instance", "ok", {"resource": uri, "prompt": "explain_request"})
                    for uri in (REQUEST, TIMELINE)
                ]
                assert shown == {uri: await read(client, uri) for uri in (REQUEST, TIMELINE)}
            else:
                hidden = await refusal(client, "explain_request")
                missing = await refusal(client, "explain_request", instance_id="REQ-0777")
                assert hidden.code == missing.code == types.INVALID_PARAMS
                assert "search_requests" in hidden.message
                assert hidden.model_dump_json().replace("0001", "0777") == missing.model_dump_json()
                rows = audit(filled.store)[before:]
                assert [(row.tool, row.error_code, row.target_id) for row in rows] == [
                    ("get_instance", "NOT_FOUND", "REQ-0001"),
                    ("get_instance", "NOT_FOUND", "REQ-0777"),
                ]
                assert [row.detail for row in rows] == [
                    {"resource": uri, "prompt": "explain_request"}
                    for uri in (REQUEST, REQUEST.replace("0001", "0777"))
                ]


@pytest.mark.parametrize("user", USERS)
async def test_only_an_admin_is_not_told_to_find_an_admin(filled: Office, user: str) -> None:
    async with clients(filled.store, "in process", "auto", (user,)) as one:
        text, data = await render(one[user], "design_process")
    assert "Travel requests. {The manager} approves." in text and SCHEMA in text
    assert (f"you act for {user}, who is not an admin" in text) == (user != ADMIN)
    assert data == {}


async def test_the_texts_name_only_tools_and_fields_that_exist(filled: Office) -> None:
    """A model follows them to the letter."""
    async with clients(filled.store, "in process", "auto", (APPLICANT,)) as one:
        tools = (await one[APPLICANT].list_tools()).tools
        texts = [(await render(one[APPLICANT], name))[0] for name in ARGUMENTS]
    known = {tool.name for tool in tools}
    known |= {
        name
        for tool in tools
        for schema in [tool.output_schema or {}, tool.input_schema]
        for part in [schema, *schema.get("$defs", {}).values()]
        for name in part.get("properties", {})
    }
    known |= {"then_asked"}  # only the timeline has it
    named = {name for text in texts for name in re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", text)}
    assert named - known == set()


async def test_the_id_of_a_request_is_completed(filled: Office) -> None:
    prompt = types.PromptReference(type="ref/prompt", name="explain_request")
    async with clients(filled.store, "in process", "auto", (APPLICANT, UNRELATED)) as desk:
        for user, ids in ((APPLICANT, ["REQ-0001"]), (UNRELATED, [])):
            result = await desk[user].complete(prompt, {"name": "instance_id", "value": "REQ"})
            assert result.completion.values == ids


async def test_a_missing_argument_and_a_busy_database_are_clean_refusals(
    filled: Office, path: Path
) -> None:
    impatient = Store(path, busy_timeout=0.05)
    async with clients(impatient, "in process", "auto", (APPLICANT,)) as one:
        with pytest.raises(MCPError) as caught:
            await one[APPLICANT].get_prompt("explain_request")
        assert caught.value.error.code == types.INVALID_PARAMS
        assert "instance_id" in caught.value.error.message
        with held(path):
            busy = await refusal(one[APPLICANT], "explain_request")
        assert busy.code == types.INTERNAL_ERROR
        assert "Try the same call again shortly." in busy.message

        execute(path, "ALTER TABLE audit_log RENAME TO misplaced")
        failed = await refusal(one[APPLICANT], "review_inbox")
        assert "The server failed unexpectedly" in failed.message


async def test_the_process_that_a_request_runs_on_is_part_of_the_explanation(
    filled: Office,
) -> None:
    async with clients(filled.store, "in process", "auto", (APPLICANT,)) as one:
        text, shown = await render(one[APPLICANT], "explain_request")
    assert "user, dana, how request REQ-0001 stands" in text
    assert shown[REQUEST]["process_key"] == PURCHASE
    assert shown[TIMELINE]["events"][0]["then_asked"][0]["user_ids"] == ["maya"]
