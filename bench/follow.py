"""What followers are told while many write: python -m bench.follow --url postgresql+psycopg://...

Two `flowforge serve-http` share the database that --url names, which `flowforge copy-to-postgres`
has filled from a dataset of bench.seed. Clients of both start requests, remind approvers and look
things up. One page reads the event stream of the first server, and one MCP client follows the
requests that people are reminded of. Exits 1 when a change was missed or told twice.

It writes to that database.
"""

import argparse
import json
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from threading import Thread
from typing import Any

import anyio
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.subscriptions import ResourceUpdated
from mcp.shared._httpx_utils import create_mcp_http_client
from sqlalchemy import select

from bench.callers import Server, callers, logged, serving
from bench.company import ITEMS
from bench.dataset import Dataset, database_url
from bench.seed import ADMIN
from flowforge.core.directory import UserId
from flowforge.resources import REQUEST
from flowforge.store import Store
from flowforge.store.schema import audit_log, instances

PATIENCE = 15  # seconds, for what was committed last


class Page:
    """Reads the stream as a browser does. A frame lists the calls that are new."""

    def __init__(self, server: Server) -> None:
        url = server.url.removesuffix("/mcp") + "/events"
        self._stream = urllib.request.urlopen(url, timeout=PATIENCE)
        self.frames: list[tuple[str, list[int]]] = []
        Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for event, data in self._events():
            self.frames.append((event, [entry["id"] for entry in json.loads(data)["activity"]]))

    def _events(self) -> Iterator[tuple[str, str]]:
        fields: dict[str, str] = {}
        for line in self._stream:
            name, _, value = line.decode().rstrip("\n").partition(": ")
            if name:
                fields[name] = value
            elif "data" in fields:
                yield fields["event"], fields["data"]
                fields = {}

    @property
    def told(self) -> list[int]:
        return [id_ for _, calls in self.frames[1:] for id_ in calls]

    def out_of_order(self) -> int:
        """Calls that came in a later frame than one with a higher id."""
        late, highest = 0, 0
        for _, calls in self.frames[1:]:
            late += sum(id_ < highest for id_ in calls)
            highest = max([highest, *calls])
        return late


async def until(happened: Any) -> None:
    with anyio.move_on_after(PATIENCE):
        while not happened():
            await anyio.sleep(0.05)


async def report(
    store: Store,
    places: list[Dataset],
    servers: list[Server],
    users: list[UserId],
    seconds: float,
) -> Any:
    with store.read() as tx:
        rows = tx.execute(
            select(instances.c.id, instances.c.applicant_id)
            .where(instances.c.status == "running", instances.c.applicant_id.in_(users))
            .order_by(instances.c.id)
        ).all()
    own = {user: [row.id for row in rows if row.applicant_id == user] for user in users}
    followed = [REQUEST.format(instance_id=id_) for ids in own.values() for id_ in ids][:200]
    notices: Counter[str] = Counter()
    codes: Counter[str] = Counter()
    page = Page(servers[0])
    await until(lambda: page.frames)

    async def work(call: Any, user: UserId, number: int, end: float) -> None:
        waiting = list(own[user])
        turn = 0
        while time.monotonic() < end:
            turn += 1
            if turn % 3 == 0 and waiting:
                reply = await call("remind_approvers", instance_id=waiting.pop())
            elif turn % 3 == 1:
                form = {"item": ITEMS[(number + turn) % len(ITEMS)], "amount": 100 + turn}
                reply = await call(
                    "start_process_instance", process_key="purchase_approval", form=form
                )
            else:
                reply = await call("list_pending_approvals")
            codes[reply.code] += 1

    async def listen(client: Client, ready: anyio.Event) -> None:
        async with client.listen(resource_subscriptions=followed) as subscription:
            ready.set()
            async for event in subscription:
                assert isinstance(event, ResourceUpdated)
                notices[event.uri] += 1

    headers = {"Authorization": f"Bearer {servers[0].tokens[ADMIN]}"}
    async with (
        create_mcp_http_client(headers=headers) as http,
        Client(streamable_http_client(servers[0].url, http_client=http)) as admin,
        callers(places[0], servers[0], users[::2]) as one,
        callers(places[1], servers[1], users[1::2]) as two,
        anyio.create_task_group() as listening,
    ):
        ready = anyio.Event()
        listening.start_soon(listen, admin, ready)
        await ready.wait()
        first = max(id_ for _, calls in page.frames for id_ in calls)
        began = time.monotonic()
        async with anyio.create_task_group() as writers:
            for place, call in enumerate([*one, *two]):
                user = [*users[::2], *users[1::2]][place]
                writers.start_soon(work, call, user, place, began + seconds)
        elapsed = time.monotonic() - began
        with store.read() as tx:
            written = set(tx.scalars(select(audit_log.c.id).where(audit_log.c.id > first)))
            reminded = set(
                tx.scalars(
                    select(audit_log.c.target_id).where(
                        audit_log.c.id > first,
                        audit_log.c.tool == "remind_approvers",
                        audit_log.c.outcome == "ok",
                    )
                )
            )
        wanted = {REQUEST.format(instance_id=id_) for id_ in reminded} & set(followed)
        await until(lambda: written <= set(page.told) and wanted <= notices.keys())
        await anyio.sleep(1)  # for anything that would come twice
        listening.cancel_scope.cancel()
    told = Counter(page.told)
    return {
        "clients": len(users),
        "seconds": round(elapsed, 1),
        "calls_per_second": round(len(written) / elapsed),
        "codes": dict(codes),
        "page": {
            "frames": dict(Counter(event for event, _ in page.frames[1:])),
            "calls_written": len(written),
            "calls_told": len(told.keys() & written),
            "missed": len(written - told.keys()),
            "told_twice": sum(count > 1 for count in told.values()),
            "committed_after_a_later_one_was_told": page.out_of_order(),
        },
        "subscriber": {
            "requests_followed": len(followed),
            "requests_changed_once": len(wanted),
            "missed": len(wanted - notices.keys()),
            "told_twice": sum(count > 1 for count in notices.values()),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.follow", description=__doc__)
    parser.add_argument("--url", required=True, type=database_url)
    parser.add_argument("--clients", type=int, default=24)
    parser.add_argument("--seconds", type=float, default=20)
    options = parser.parse_args()
    store = Store(options.url)
    with store.read() as tx:
        users = list(
            tx.scalars(
                select(instances.c.applicant_id)
                .where(instances.c.status == "running")
                .distinct()
                .order_by(instances.c.applicant_id)
                .limit(options.clients)
            )
        )
    url = options.url.render_as_string(hide_password=False)
    with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
        places = [Dataset(Path(one)), Dataset(Path(two))]  # only for the logs of the servers
        with ExitStack() as running:
            servers = [
                running.enter_context(serving(place, [ADMIN, *users], FLOWFORGE_DATABASE_URL=url))
                for place in places
            ]
            result = anyio.run(report, store, places, servers, users, options.seconds)
        result["logged"] = [logged(place) for place in places]
    print(json.dumps(result, indent=2))
    parts = result["page"], result["subscriber"]
    sys.exit(any(part["missed"] or part["told_twice"] for part in parts))


if __name__ == "__main__":
    main()
