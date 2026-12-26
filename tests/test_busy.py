"""What each way into the server answers while the database takes no more connections, or lets
nobody write. Every one has to say that it is busy, and none may look like a defect."""

from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractContextManager, asynccontextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp import Client, types
from mcp.shared.exceptions import MCPError
from office import Office, over_http, signed_in
from starlette.applications import Starlette

from flowforge import http, web
from flowforge.calls import App
from flowforge.core.directory import UserId
from flowforge.identity import FixedTokens
from flowforge.server import build_server
from flowforge.store import Store, StoreBusy, Tx, list_audit
from flowforge.web import create_app

REQUEST = "flowforge://requests/REQ-0001"
AGAIN = "Another process is using the database, so nothing was changed. Try the same call again"


class Crowded(Store):
    """As if others had all the connections of the server while `is_full` is set."""

    is_full = False

    def _checked(self, transaction: AbstractContextManager[Tx]) -> AbstractContextManager[Tx]:
        if self.is_full:
            raise StoreBusy
        return transaction

    def read(self) -> AbstractContextManager[Tx]:
        return self._checked(super().read())

    def write(self) -> AbstractContextManager[Tx]:
        return self._checked(super().write())


@pytest.fixture
def crowded(office: Office) -> Crowded:
    office.buy()
    return Crowded(office.path)


# --- MCP ---


@asynccontextmanager
async def maya(store: Store) -> AsyncIterator[Client]:
    app = App(store, FixedTokens({"token-of-maya": UserId("maya")}))
    with over_http(build_server(app)) as url:
        async with signed_in(url, "token-of-maya") as client:
            yield client


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("get_instance", {"instance_id": "REQ-0001"}),
        ("start_process_instance", {"process_key": "purchase_approval", "form": {}}),
        ("approve_request", {"task_id": "REQ-0001-T2"}),
    ],
)
async def test_a_tool_answers_with_its_envelope(
    crowded: Crowded, caplog: pytest.LogCaptureFixture, tool: str, arguments: dict[str, Any]
) -> None:
    with crowded.read() as tx:
        rows = len(list_audit(tx))
    async with maya(crowded) as client:
        crowded.is_full = True
        result = await client.call_tool(tool, arguments)
    assert result.is_error and result.structured_content is not None
    assert result.structured_content["error"]["code"] == "BUSY"
    assert result.structured_content["error"]["message"].startswith(AGAIN)
    assert f"No audit row could be written for tool='{tool}'" in caplog.text
    crowded.is_full = False
    with crowded.read() as tx:
        assert len(list_audit(tx)) == rows


@pytest.mark.anyio
async def test_what_has_no_envelope_answers_with_the_same_text(crowded: Crowded) -> None:
    prompt = types.PromptReference(type="ref/prompt", name="explain_request")
    async with maya(crowded) as client:
        crowded.is_full = True
        for ask in (
            lambda: client.read_resource(REQUEST),
            lambda: client.read_resource("flowforge://processes"),
            lambda: client.get_prompt("review_inbox"),
            lambda: client.get_prompt("design_process", {"goal": "Buy an oscilloscope"}),
            lambda: client.complete(prompt, {"name": "instance_id", "value": "REQ"}),
        ):
            with pytest.raises(MCPError) as caught:
                await ask()
            assert caught.value.error.code == types.INTERNAL_ERROR
            assert caught.value.error.message.startswith(AGAIN)


@pytest.mark.anyio
async def test_a_subscription_answers_with_the_same_text(crowded: Crowded) -> None:
    async with maya(crowded) as client:
        crowded.is_full = True
        with pytest.raises(MCPError) as caught:
            async with client.listen(resource_subscriptions=[REQUEST]) as events:
                async for _ in events:
                    pass
    assert caught.value.error.message.startswith(AGAIN)


@pytest.mark.anyio
async def test_a_second_subscription_answers_with_the_same_text(
    crowded: Crowded, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_connection(*_: object) -> None:
        raise StoreBusy

    async with maya(crowded) as client:
        async with client.listen(resource_subscriptions=[REQUEST]):
            # Whoever joins others first tells them what has changed, and that reads the log.
            monkeypatch.setattr("flowforge.subscriptions.changes_after", no_connection)
            with pytest.raises(MCPError) as caught:
                async with client.listen(resource_subscriptions=[REQUEST]) as events:
                    async for _ in events:
                        pass
    assert caught.value.error.message.startswith(AGAIN)


# --- HTTP ---


@pytest.fixture
def site(crowded: Crowded, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """All of `serve-http`, with sign-in, the page and REST."""
    built: list[Starlette] = []
    monkeypatch.setattr(web, "run", lambda build, _listener: built.append(build(lambda: False)))
    http.serve(crowded, web.HOST, 0)
    # As the server does it: an exception that nothing answers becomes a 500.
    with TestClient(built[0], f"http://{web.HOST}", raise_server_exceptions=False) as client:
        yield client


def test_a_token_that_cannot_be_looked_up_is_not_an_error_of_the_server(
    crowded: Crowded, site: TestClient
) -> None:
    signed_in = {"Authorization": "Bearer some-token"}
    crowded.is_full = True
    answer = site.post("/mcp", headers=signed_in, json={})
    assert (answer.status_code, answer.headers["Retry-After"]) == (503, "1")
    assert answer.json()["error"] == "temporarily_unavailable"
    crowded.is_full = False
    assert site.post("/mcp", headers=signed_in, json={}).status_code == 401


READS = [
    "/health",
    "/api/processes",
    "/api/processes/purchase_approval/versions/1/paths",
    "/api/requests",
    "/api/requests/REQ-0001",
    "/api/requests/REQ-0001/steps",
    "/api/audit",
    "/api/pipeline",
    "/api/telemetry",
]


@pytest.mark.parametrize("address", READS)
def test_rest_says_when_to_ask_again(
    crowded: Crowded, site: TestClient, caplog: pytest.LogCaptureFixture, address: str
) -> None:
    alone = TestClient(create_app(crowded, lambda: False), f"http://{web.HOST}")
    crowded.is_full = True
    for client in (site, alone):
        answer = client.get(address)
        assert (answer.status_code, answer.headers["Retry-After"]) == (503, "1")
        assert "Try again shortly" in answer.json()["detail"]
    assert "already started" not in caplog.text
    crowded.is_full = False
    assert site.get(address).status_code == 200


def test_the_stream_ends_so_that_the_browser_comes_back(crowded: Crowded, site: TestClient) -> None:
    crowded.is_full = True
    for place in ({}, {"Last-Event-ID": "1"}):
        answer = site.get("/events", headers=place)
        assert (answer.status_code, answer.text) == (200, "")
