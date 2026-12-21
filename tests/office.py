"""People who use the tools as an agent does: through the server, with every call audited."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any

import anyio
from definitions import PURCHASE
from mcp import Client, types
from mcp.server.mcpserver import MCPServer

from flowforge.__main__ import find_principal
from flowforge.calls import App
from flowforge.core.directory import UserId
from flowforge.server import build_server
from flowforge.store import Store


def dump(path: Path) -> list[str]:
    """Everything that is stored."""
    with closing(sqlite3.connect(path)) as conn:
        return list(conn.iterdump())


def execute(path: Path, *statements: str) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        for statement in statements:
            conn.execute(statement)


async def agree(_context: Any, _params: types.ElicitRequestParams) -> types.ElicitResult:
    return types.ElicitResult(action="accept", content={})


class Office:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.store = Store(path)
        self.store.initialize()
        self.time = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
        self._server = cache(self._new_server)  # building one takes longer than a call

    def _new_server(self, user: str, tokens: bool) -> MCPServer[App]:
        principal = find_principal(self.store, UserId(user))
        return build_server(App(self.store, principal, lambda: self.time, tokens))

    def call(self, user: str, tool: str, /, *, tokens: bool = False, **arguments: Any) -> Any:
        async def once() -> Any:
            server = self._server(user, tokens)
            async with Client(server, elicitation_callback=agree) as client:
                return (await client.call_tool(tool, arguments)).structured_content

        self.time += timedelta(minutes=1)
        return anyio.run(once)

    def ok(self, user: str, tool: str, /, **arguments: Any) -> Any:
        envelope = self.call(user, tool, **arguments)
        assert envelope["ok"], envelope["error"]
        return envelope["data"]

    def refused(self, user: str, tool: str, code: str, /, **arguments: Any) -> Any:
        """The error of a call that has to fail with this code and leave everything as it was."""
        before = self.dump()
        envelope = self.call(user, tool, **arguments)
        assert not envelope["ok"] and envelope["error"]["code"] == code, envelope
        assert self.dump() == before
        return envelope["error"]

    def dump(self) -> list[str]:
        """Everything that is stored except the audit log, which gets a row for every call."""
        return [line for line in dump(self.path) if "audit_log" not in line]

    def publish(self, definition: dict[str, Any]) -> None:
        self.ok("alice", "create_process", definition=definition)
        self.ok("alice", "publish_process", process_key=definition["key"])

    def buy(self, amount: float = 8000, item: str = "Oscilloscope", user: str = "dana") -> str:
        form = {"item": item, "amount": amount}
        view = self.ok(user, "start_process_instance", process_key=PURCHASE, form=form)
        return str(view["instance_id"])

    def pending(self, user: str) -> list[Any]:
        return list(self.ok(user, "list_pending_approvals")["items"])

    def task(self, user: str, instance_id: str = "REQ-0001") -> str:
        [task_id] = [i["task_id"] for i in self.pending(user) if i["instance_id"] == instance_id]
        return str(task_id)

    def approve(self, user: str, instance_id: str = "REQ-0001", **arguments: Any) -> Any:
        task_id = self.task(user, instance_id)
        return self.ok(user, "approve_request", task_id=task_id, **arguments)["instance"]

    def reject(self, user: str, comment: str, instance_id: str = "REQ-0001") -> Any:
        task_id = self.task(user, instance_id)
        return self.ok(user, "reject_request", task_id=task_id, comment=comment)["instance"]

    def transfer(
        self, giver: str, receiver: str, instance_id: str = "REQ-0001", **arguments: Any
    ) -> Any:
        task_id = self.task(giver, instance_id)
        arguments |= {"task_id": task_id, "to_user_id": receiver}
        return self.ok(giver, "transfer_task", **arguments)

    def resubmit(self, amount: float = 6000, instance_id: str = "REQ-0001", **more: Any) -> Any:
        form = {"item": "Oscilloscope", "amount": amount} | more
        return self.ok("dana", "resubmit_request", instance_id=instance_id, form=form)

    def show(self, user: str, instance_id: str = "REQ-0001") -> Any:
        return self.ok(user, "get_instance", instance_id=instance_id)
