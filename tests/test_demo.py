"""Follows docs/demo.md with the servers from .mcp.json. The headings below are its steps."""

import json
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client, StdioServerParameters, types

from flowforge.examples import load_example

ROOT = Path(__file__).parent.parent
ROLES = ("admin", "employee", "manager", "finance", "it")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Demo:
    def __init__(self, clients: dict[str, Client]) -> None:
        self.clients = clients
        self.answer = True
        self.questions: list[str] = []

    async def elicit(self, _context: Any, params: types.ElicitRequestParams) -> types.ElicitResult:
        self.questions.append(params.message)
        return types.ElicitResult(action="accept", content={"confirm": self.answer})

    async def call(self, role: str, tool: str, **arguments: Any) -> dict[str, Any]:
        envelope = (await self.clients[role].call_tool(tool, arguments)).structured_content
        assert envelope is not None
        return envelope

    async def ok(self, role: str, tool: str, **arguments: Any) -> Any:
        envelope = await self.call(role, tool, **arguments)
        assert envelope["ok"], envelope["error"]
        return envelope["data"]

    async def refused(self, role: str, tool: str, **arguments: Any) -> str:
        envelope = await self.call(role, tool, **arguments)
        assert not envelope["ok"]
        return str(envelope["error"]["code"])

    async def request(self, item: str, amount: int) -> str:
        form = {"item": item, "amount": amount}
        started = await self.ok(
            "employee", "start_process_instance", process_key="purchase_approval", form=form
        )
        return str(started["instance_id"])

    async def approve(self, role: str, instance_id: str, **arguments: Any) -> dict[str, Any]:
        items = (await self.ok(role, "list_pending_approvals"))["items"]
        [task] = [item["task_id"] for item in items if item["instance_id"] == instance_id]
        view = await self.ok(role, "approve_request", task_id=task, **arguments)
        instance: dict[str, Any] = view["instance"]
        return instance


def at(instance: dict[str, Any]) -> set[str]:
    return {node["node_id"] for node in instance["current_nodes"]}


def parameters(role: str, database: Path, **env: str) -> StdioServerParameters:
    entry = json.loads((ROOT / ".mcp.json").read_text("utf-8"))["mcpServers"][f"flowforge-{role}"]
    assert (entry["command"], entry["args"]) == ("uv", ["run", "flowforge", "serve"])
    # The same entry point without uv, so that the test uses the environment it runs in.
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "flowforge", "serve"],
        env=entry["env"] | {"FLOWFORGE_DB": str(database)} | env,
    )


@pytest.mark.anyio
async def test_the_demo_script(tmp_path: Path) -> None:
    database = tmp_path / "flowforge.db"
    demo = Demo({})
    key = "purchase_approval"
    with anyio.fail_after(60):
        async with AsyncExitStack() as stack:
            for role in ROLES:
                client = Client(parameters(role, database), elicitation_callback=demo.elicit)
                demo.clients[role] = await stack.enter_async_context(client)
                assert len((await client.list_tools()).tools) == 11

            # 1. An employee cannot build a process
            definition = load_example(key)
            code = await demo.refused("employee", "create_process", definition=definition)
            assert code == "PERMISSION_DENIED"

            # 2. Build a process from a description
            draft = await demo.ok("admin", "create_process", definition=definition)
            assert (draft["version_no"], draft["validation"]["valid"]) == (1, True)

            # 3. Break it on purpose
            broken = load_example(key)
            [finance] = [flow for flow in broken["flows"] if "condition" in flow]
            finance["condition"]["field"] = "total"
            draft = await demo.ok(
                "admin", "update_process_draft", process_key=key, definition=broken
            )
            [issue] = draft["validation"]["issues"]
            assert (issue["code"], issue["element_id"]) == ("UNKNOWN_FIELD", "to_finance")
            code = await demo.refused("admin", "publish_process", process_key=key)
            assert code == "VALIDATION_FAILED"
            await demo.ok("admin", "update_process_draft", process_key=key, definition=definition)
            assert (await demo.ok("admin", "validate_process", process_key=key))["valid"]

            # 4. Publish with confirmation
            assert demo.questions == []
            demo.answer = False
            code = await demo.refused("admin", "publish_process", process_key=key)
            assert code == "CONFIRMATION_DECLINED"
            assert (await demo.ok("admin", "get_process", process_key=key))["current"] is None
            demo.answer = True
            await demo.ok("admin", "publish_process", process_key=key)
            assert '[if "amount" > 5000]' in demo.questions[-1]

            # 5. A request for 8,000 USD
            assert await demo.request("Oscilloscope", 8000) == "REQ-0001"
            instance = await demo.approve("manager", "REQ-0001", comment="Needed for the lab")
            assert 'waits for "Finance review"' in demo.questions[-1]
            assert at(instance) == {"finance_review"}

            # 6. The wrong person cannot approve
            asked = len(demo.questions)
            [task] = [t["task_id"] for t in instance["tasks"] if t["status"] == "pending"]
            assert await demo.refused("it", "approve_request", task_id=task) == "NOT_ASSIGNEE"
            assert len(demo.questions) == asked
            assert (await demo.approve("finance", "REQ-0001"))["status"] == "completed"
            assert "Notifies: Olivia Reed" in demo.questions[-1]

            # 7. A request for 3,000 USD
            assert await demo.request("Desk", 3000) == "REQ-0002"
            assert (await demo.approve("manager", "REQ-0002"))["status"] == "completed"

            # 8. Two approvals in parallel
            equipment = "equipment_request"
            await demo.ok("admin", "create_process", definition=load_example(equipment))
            await demo.ok("admin", "publish_process", process_key=equipment)
            started = await demo.ok(
                "employee",
                "start_process_instance",
                process_key=equipment,
                form={"equipment": "laptop", "estimated_cost": 1800},
            )
            assert started["instance_id"] == "REQ-0003"
            assert at(started) == {"it_review", "finance_review"}
            instance = await demo.approve("it", "REQ-0003")
            assert (instance["status"], at(instance)) == ("running", {"merge", "finance_review"})
            assert (await demo.approve("finance", "REQ-0003"))["status"] == "completed"

            # 9. Change a published process while a request is running
            assert await demo.request("Spectrum analyzer", 8000) == "REQ-0004"
            await demo.ok("admin", "create_draft_from_published", process_key=key)
            finance = next(flow for flow in definition["flows"] if "condition" in flow)
            finance["condition"]["value"] = 10_000
            await demo.ok("admin", "update_process_draft", process_key=key, definition=definition)
            published = await demo.ok("admin", "publish_process", process_key=key)
            assert (published["version_no"], published["replaces_version"]) == (2, 1)
            assert "replaces version 1" in demo.questions[-1]
            changes = [line[:4] for line in demo.questions[-1].splitlines()]
            assert (changes.count("  - "), changes.count("  + ")) == (1, 1)
            assert await demo.request("Spectrum analyzer", 8000) == "REQ-0005"
            assert at(await demo.approve("manager", "REQ-0004")) == {"finance_review"}
            assert (await demo.approve("manager", "REQ-0005"))["status"] == "completed"

            # 10. The token path in a client that supports elicitation
            manager = Client(
                parameters("manager", database, FLOWFORGE_CONFIRM="token"),
                elicitation_callback=demo.elicit,
            )
            demo.clients["manager"] = await stack.enter_async_context(manager)
            asked = len(demo.questions)
            await demo.request("Desk", 100)
            [item] = (await demo.ok("manager", "list_pending_approvals"))["items"]
            arguments = {"task_id": item["task_id"]}
            envelope = await demo.call("manager", "approve_request", **arguments)
            assert envelope["error"]["code"] == "CONFIRMATION_REQUIRED"
            arguments["confirmation_token"] = envelope["error"]["details"]["confirmation_token"]
            await demo.ok("manager", "approve_request", **arguments)
            assert await demo.refused("manager", "approve_request", **arguments) == "INVALID_STATE"
            assert len(demo.questions) == asked
