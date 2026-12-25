"""How much a model has to read. Every byte here takes room in the context of an agent."""

import anyio
import pytest
from mcp import Client
from pydantic import BaseModel
from sqlalchemy import func, select

from bench import seed
from bench.dataset import Dataset
from flowforge.__main__ import find_principal
from flowforge.calls import App
from flowforge.core.directory import UserId
from flowforge.server import build_server
from flowforge.store.schema import audit_log
from flowforge.usecases.resources import ACTIONS

# About 5% above what was measured on 2026-12-25.
CEILINGS = {
    "tools/list": 97_500,
    "resources/list and resources/templates/list": 4_250,
    "prompts/list": 1_120,
    "design_process": 1_850,
    "review_inbox": 10_700,
    "explain_request": 15_000,
    "list_pending_approvals": 17_800,
    "search_requests": 13_000,
    "get_audit_log": 43_100,
}
# A user for whom the default answer is a full page, the name of the list, and the default limit.
FULL_PAGES = {
    "list_pending_approvals": ("frank", "items", 20),
    "search_requests": ("alice", "requests", 20),
    "get_audit_log": ("alice", "rows", 50),
}


def size(result: BaseModel) -> int:
    """Of the result as JSON. That of a tool has the envelope twice: as text and as structure."""
    return len(result.model_dump_json(by_alias=True, exclude_none=True).encode())


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> dict[str, int]:
    """All in one go and in this order, because every call adds a row to the audit log."""
    dataset = Dataset(tmp_path_factory.mktemp("budget"))
    seed.fill(dataset, 7, 2000, 10_000)
    store = dataset.store()

    def longest_story() -> str:
        """The request with the most events."""
        with store.read() as tx:
            events = (
                select(audit_log.c.target_id)
                .where(audit_log.c.outcome == "ok", audit_log.c.tool.in_(ACTIONS))
                .group_by(audit_log.c.target_id)
                .order_by(func.count().desc(), audit_log.c.target_id)
            )
            return str(tx.scalars(events.limit(1)).one())

    prompts: dict[str, tuple[str, dict[str, str]]] = {
        "design_process": ("alice", {"goal": "Travel requests, approved by the manager."}),
        "review_inbox": ("frank", {}),  # 20 items
        "explain_request": ("alice", {"instance_id": longest_story()}),
    }

    async def measure() -> dict[str, int]:
        sizes = {}
        for tool, (user, name, limit) in FULL_PAGES.items():
            principal = find_principal(store, UserId(user))
            app = App(store, principal, lambda: seed.FIRST_DAY + seed.SPAN)
            async with Client(build_server(app)) as client:
                sizes["tools/list"] = size(await client.list_tools())
                sizes["resources/list and resources/templates/list"] = size(
                    await client.list_resources()
                ) + size(await client.list_resource_templates())
                answer = await client.call_tool(tool, {})
            assert answer.structured_content is not None
            assert len(answer.structured_content["data"][name]) == limit, "the page is not full"
            sizes[tool] = size(answer)
        for name, (user, arguments) in prompts.items():
            app = App(store, find_principal(store, UserId(user)))
            async with Client(build_server(app)) as client:
                sizes["prompts/list"] = size(await client.list_prompts())
                sizes[name] = size(await client.get_prompt(name, arguments))
        return sizes

    return anyio.run(measure)


@pytest.mark.parametrize("what", CEILINGS)
def test_what_a_model_has_to_read_stays_within_its_budget(
    measured: dict[str, int], what: str
) -> None:
    ceiling = CEILINGS[what]
    assert measured[what] <= ceiling, (
        f"{what} is {measured[what]:,} bytes and its ceiling is {ceiling:,}. Every agent pays for "
        "this with room in its context, so first try to say it in less. Raise the ceiling in "
        "CEILINGS only on purpose, and say in the commit message what the bytes are for."
    )
