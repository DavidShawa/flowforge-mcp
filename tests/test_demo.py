"""Follows docs/demo.md with the servers from .mcp.json. The headings below are its steps."""

import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import pytest
from definitions import purchase
from mcp import Client, StdioServerParameters, types

from flowforge.core.directory import UserId
from flowforge.examples import load_example
from flowforge.store import AuditEntry, Store, insert_audit, list_audit

ROOT = Path(__file__).parent.parent
DEMO = (ROOT / "docs/demo.md").read_text("utf-8")
CONTRACT_REVIEW = {
    "key": "contract_review",
    "name": "Contract Review",
    "form_fields": [
        {"name": "supplier", "type": "string"},
        {"name": "annual_value", "type": "number", "min": 0.01},
    ],
    "nodes": [
        {"type": "startEvent", "id": "start", "name": "Submitted"},
        {
            "type": "userTask",
            "id": "finance",
            "name": "Finance approval",
            "assignee": {"kind": "role", "role": "finance"},
            "completion": "all",
        },
        {"type": "endEvent", "id": "end", "name": "Approved"},
    ],
    "flows": [
        {"id": "to_finance", "source": "start", "target": "finance"},
        {"id": "to_end", "source": "finance", "target": "end"},
    ],
}
ROLES = ("admin", "employee", "manager", "finance", "it")


class Demo:
    def __init__(self, clients: dict[str, Client]) -> None:
        self.clients = clients
        self.answer = True
        self.questions: list[str] = []

    async def elicit(self, _context: Any, params: types.ElicitRequestParams) -> types.ElicitResult:
        self.questions.append(params.message)
        if not self.answer:
            return types.ElicitResult(action="decline")
        return types.ElicitResult(action="accept", content={})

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
        return await self.decide(role, "approve_request", instance_id, **arguments)

    async def decide(
        self, role: str, tool: str, instance_id: str, **arguments: Any
    ) -> dict[str, Any]:
        items = (await self.ok(role, "list_pending_approvals"))["items"]
        [task] = [item["task_id"] for item in items if item["instance_id"] == instance_id]
        view = await self.ok(role, tool, task_id=task, **arguments)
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
                assert len((await client.list_tools()).tools) == 20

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
            assert await demo.refused("it", "approve_request", task_id=task) == "NOT_FOUND"
            assert await demo.refused("employee", "approve_request", task_id=task) == "NOT_ASSIGNEE"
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
            assert (instance["status"], at(instance)) == ("running", {"finance_review"})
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

            # 10. An amount of 0 is refused
            envelope = await demo.call(
                "employee",
                "start_process_instance",
                process_key=key,
                form={"item": "Webcam", "amount": 0},
            )
            assert envelope["error"]["code"] == "INVALID_INPUT"
            assert envelope["error"]["details"]["issues"] == [
                {"path": "amount", "message": "Expected 0.01 or more."}
            ]

            # 11. Reject a request
            assert await demo.request("3D printer", 4000) == "REQ-0006"
            reason = "Say what it is for, and look for a cheaper one"
            instance = await demo.decide("manager", "reject_request", "REQ-0006", comment=reason)
            assert "goes back to Dana Lee" in demo.questions[-1]
            assert "A rejection cannot be undone." in demo.questions[-1]
            assert instance["status"] == "returned"

            # 12. Read why, and resubmit it
            returned = (await demo.ok("employee", "get_instance", instance_id="REQ-0006"))[
                "returned"
            ]
            assert (returned["node_id"], returned["rejected_by"]) == ("manager_approval", "maya")
            assert returned["comment"] == reason
            asked = len(demo.questions)
            justification = "Prints housings for the test bench"
            instance = await demo.ok(
                "employee",
                "resubmit_request",
                instance_id="REQ-0006",
                form={"item": "3D printer", "amount": 3500, "justification": justification},
            )
            assert len(demo.questions) == asked
            assert (instance["status"], instance["round"]) == ("running", 2)
            assert at(instance) == {"manager_approval"}
            assert (await demo.approve("manager", "REQ-0006"))["status"] == "completed"

            # 13. A step that everyone has to approve
            await demo.ok("admin", "create_process", definition=CONTRACT_REVIEW)
            await demo.ok("admin", "publish_process", process_key="contract_review")
            assert "everyone has to approve" in demo.questions[-1]
            started = await demo.ok(
                "employee",
                "start_process_instance",
                process_key="contract_review",
                form={"supplier": "Bluefield Cables", "annual_value": 12_000},
            )
            assert started["instance_id"] == "REQ-0007"
            assert [task["candidates"] for task in started["tasks"]] == [["fiona"], ["frank"]]
            instance = await demo.approve("finance", "REQ-0007")
            assert instance["status"] == "running"
            [step] = instance["current_nodes"]
            assert (step["approved_by"], step["waiting_for"]) == (["frank"], ["fiona"])
            fiona = Client(
                parameters("it", database, FLOWFORGE_USER="fiona"),
                elicitation_callback=demo.elicit,
            )
            demo.clients["it"] = await stack.enter_async_context(fiona)
            assert (await demo.approve("it", "REQ-0007"))["status"] == "completed"

            # 14. The token path in a client that supports elicitation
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
            manager = Client(parameters("manager", database), elicitation_callback=demo.elicit)
            demo.clients["manager"] = await stack.enter_async_context(manager)
            ines = Client(parameters("it", database), elicitation_callback=demo.elicit)
            demo.clients["it"] = await stack.enter_async_context(ines)

            # 15. Ask who would approve, before starting
            form = {"item": "Laser cutter", "amount": 12_000}
            laser = {"process_key": key, "form": form}
            path = (await demo.ok("employee", "simulate_request", **laser))["path"]
            asks = [node["approvers"] for node in path if node["kind"] == "approval"]
            assert asks == [["maya"], ["fiona", "frank"]]
            tells = [node["recipients"] for node in path if node["kind"] == "notification"]
            assert tells == [["olivia"]]

            # 16. Retry a start without a second request
            laser["idempotency_key"] = "laser-1"
            starts = [await demo.ok("employee", "start_process_instance", **laser) for _ in "12"]
            assert [(s["instance_id"], s["is_replay"]) for s in starts] == [
                ("REQ-0009", False),
                ("REQ-0009", True),
            ]
            other = laser | {"form": form | {"amount": 13_000}}
            error = (await demo.call("employee", "start_process_instance", **other))["error"]
            assert error["code"] == "INVALID_INPUT"
            assert "REQ-0009" in error["message"] and "a different form" in error["message"]

            # 17. Find a request without its id
            mine = {"involvement": "started_by_me", "status": "running"}
            found = (await demo.ok("employee", "search_requests", **mine))["requests"]
            assert [(request["instance_id"], request["waits_for"]) for request in found] == [
                ("REQ-0009", ["maya"]),
                ("REQ-0004", ["fiona", "frank"]),
            ]
            assert (await demo.ok("finance", "search_requests", text="laser"))["requests"] == []

            # 18. Remind the approvers
            await demo.approve("manager", "REQ-0009")
            sent = await demo.ok("employee", "remind_approvers", instance_id="REQ-0009")
            assert sent["recipients"] == ["fiona", "frank"]

            # 19. Hand a task to someone else
            items = (await demo.ok("finance", "list_pending_approvals"))["items"]
            assert [(item["instance_id"], item["times_reminded"]) for item in items] == [
                ("REQ-0009", 1),
                ("REQ-0004", 0),
            ]
            task = {"task_id": items[0]["task_id"]}
            asked = len(demo.questions)
            note = "You know this supplier"
            await demo.ok("finance", "transfer_task", **task, to_user_id="ines", comment=note)
            assert await demo.refused("finance", "approve_request", **task) == "NOT_ASSIGNEE"
            assert len(demo.questions) == asked

            # 20. Get help with a comment
            context = await demo.ok("it", "get_comment_context", **task)
            assert context["form"] == form
            assert [c["comment"] for c in context["earlier_comments"]] == [note]
            comment = "The price is in line with what this supplier charges."
            instance = await demo.approve("it", "REQ-0009", comment=comment)
            assert comment in demo.questions[-1]
            assert instance["status"] == "completed"

            # 21. Read the audit log
            rows = (await demo.ok("employee", "get_audit_log", instance_id="REQ-0009"))["rows"]
            told = {(row["actor_id"], row["tool"], row["outcome"]) for row in rows}
            assert ("ines", "get_comment_context", "ok") in told
            assert ("frank", "approve_request", "denied") in told
            assert await demo.refused("employee", "get_audit_log") == "PERMISSION_DENIED"
            denied = (await demo.ok("admin", "get_audit_log", outcome="denied"))["rows"]
            assert [(row["actor_id"], row["tool"]) for row in denied] == [
                ("dana", "get_audit_log"),
                ("frank", "approve_request"),
                ("dana", "approve_request"),
                ("dana", "create_process"),
            ]
            hidden = await demo.ok("admin", "get_audit_log", actor="ines", outcome="failed")
            assert [(row["tool"], row["error_code"]) for row in hidden["rows"]] == [
                ("approve_request", "NOT_FOUND")
            ]

            # 22. Try a change on past requests before publishing it
            await demo.ok("admin", "create_draft_from_published", process_key=key)
            stricter = purchase(3000)
            await demo.ok("admin", "update_process_draft", process_key=key, definition=stricter)
            report = await demo.ok("admin", "backtest_draft", process_key=key)
            assert (report["published_version"], report["draft_version"]) == (2, 3)
            counts = report["requests"]
            assert (counts["tried"], counts["same_path"], counts["other_path"]) == (7, 3, 4)
            [added] = report["added_steps"]
            assert (added["node_id"], added["requests"]) == ("finance_review", 4)
            [example] = report["examples"]
            assert example["instance_id"] == "REQ-0006"
            assert example["condition_values"] == {"amount": 4000}


@pytest.mark.skipif(not shutil.which("sqlite3"), reason="needs the sqlite3 command")
def test_the_audit_command_works_whether_or_not_a_server_is_running(tmp_path: Path) -> None:
    [command] = re.findall(r"```sh\n(sqlite3 .*?)```", DEMO, re.DOTALL)
    path = tmp_path / "flowforge.db"
    env = os.environ | {"FLOWFORGE_DB": str(path)}
    subprocess.run([sys.executable, "-m", "flowforge", "reset"], env=env, check=True)

    def rows() -> subprocess.CompletedProcess[str]:
        return subprocess.run(command, shell=True, cwd=tmp_path, capture_output=True, text=True)

    assert [file.name for file in tmp_path.iterdir()] == ["flowforge.db"]  # nothing has it open
    closed = rows()
    assert (closed.returncode, closed.stdout, closed.stderr) == (0, "", "")

    store = Store(path)
    entry = AuditEntry(datetime.now(UTC), UserId("dana"), "get_process", None, None, "ok")
    with store.write() as tx:
        insert_audit(tx, entry)
    with store.read() as tx:
        assert list_audit(tx) == [entry]
        running = rows()
    assert (running.returncode, running.stderr) == (0, "")
    assert "|dana|get_process|" in running.stdout
