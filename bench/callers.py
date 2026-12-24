"""One tool call by one person, either straight into the use cases or over HTTP."""

import os
import secrets
import subprocess
import sys
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from typing import Any, Protocol, cast

import anyio
import anyio.to_thread
from mcp import Client, types
from mcp.client import ClientRequestContext
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from bench.dataset import Dataset
from flowforge import calls, tools, usecases
from flowforge.calls import App, ToolResult
from flowforge.confirm import Confirmed, TokenRequired
from flowforge.core.directory import Principal, UserId
from flowforge.store import Store, load_directory
from flowforge.usecases import Done

CONFIRMED: Mapping[str, Callable[..., Done[Any]]] = {
    "approve_request": usecases.approve_request,
    "reject_request": usecases.reject_request,
    "publish_process": usecases.publish_process,
}


@dataclass(frozen=True)
class Reply:
    code: str  # "ok", or the error code
    data: Any
    details: Mapping[str, Any]  # of the error
    answer_bytes: int  # of the envelope as JSON, once
    result_bytes: int | None = None  # of the MCP result, which has the envelope twice

    @property
    def ok(self) -> bool:
        return self.code == "ok"


class Caller(Protocol):
    async def __call__(self, tool: str, /, **arguments: Any) -> Reply: ...


# --- direct ---


def answer(
    store: Store,
    principal: Principal,
    now: datetime | None,
    tool: str,
    arguments: Mapping[str, Any],
    *,
    agrees: bool = True,
) -> ToolResult[Any]:
    """The function of the tool, with its transaction, role check and audit row, but without MCP.

    A tool that needs a confirmation gets it at once when the person agrees. Otherwise it answers
    with a token, as for a client that cannot ask.
    """
    app = App(store, principal, (lambda: now) if now else (lambda: datetime.now(UTC)))
    request = SimpleNamespace(lifespan_context=app, params={"name": tool})
    ctx = cast(calls.Ctx, SimpleNamespace(request_context=request))
    function = getattr(tools, tool)
    if usecase := CONFIRMED.get(tool):
        token = arguments.get("confirmation_token")
        asked = {name: value for name, value in arguments.items() if name != "confirmation_token"}
        checked = calls.preview(ctx, token, usecase, **asked)
        if agrees and isinstance(checked, TokenRequired):
            checked = Confirmed(checked.fingerprint)
        function = partial(function, outcome=checked)
    return cast(ToolResult[Any], function(ctx, **arguments))


class Direct:
    """Threads in one process that share one Store, as the tools do in serve-http."""

    def __init__(self, store: Store, user: UserId, threads: anyio.CapacityLimiter, agrees: bool):
        with store.read() as tx:
            self._principal = load_directory(tx).principal(user)
        self._store, self._threads, self._agrees = store, threads, agrees

    async def __call__(self, tool: str, /, **arguments: Any) -> Reply:
        call = partial(
            answer, self._store, self._principal, None, tool, arguments, agrees=self._agrees
        )
        result = await anyio.to_thread.run_sync(call, limiter=self._threads)
        size = len(result.model_dump_json().encode())
        if result.error:
            return Reply(result.error.code, None, result.error.details or {}, size)
        return Reply("ok", result.data and result.data.model_dump(mode="json"), {}, size)


# --- http ---


async def _agree(
    context: ClientRequestContext, params: types.ElicitRequestParams
) -> types.ElicitResult:
    return types.ElicitResult(action="accept", content={})


class Http:
    def __init__(self, client: Client) -> None:
        self._client = client

    async def __call__(self, tool: str, /, **arguments: Any) -> Reply:
        try:
            result = await self._client.call_tool(tool, arguments)
        except Exception as error:
            return Reply(f"CLIENT_{type(error).__name__}", None, {"message": str(error)}, 0)
        size = len(result.model_dump_json(by_alias=True, exclude_none=True).encode())
        envelope = result.structured_content
        if envelope is None:
            return Reply("NO_ENVELOPE", None, {"content": str(result.content)}, 0, size)
        [text] = result.content
        once = len(text.text.encode()) if isinstance(text, types.TextContent) else 0
        if envelope["ok"]:
            return Reply("ok", envelope["data"], {}, once, size)
        refusal = envelope["error"]
        return Reply(refusal["code"], None, refusal["details"] or {}, once, size)


@dataclass(frozen=True)
class Server:
    url: str
    process: subprocess.Popen[str]
    tokens: Mapping[str, str]

    def cpu_seconds(self) -> float:
        shown = subprocess.run(
            ["ps", "-o", "time=", "-p", str(self.process.pid)],
            capture_output=True,
            text=True,
            check=True,
        )
        days, _, clock = shown.stdout.strip().rpartition("-")
        seconds = 0.0
        for part in clock.split(":"):
            seconds = seconds * 60 + float(part)
        return seconds + 86400 * int(days or 0)


@contextmanager
def serving(dataset: Dataset, users: Iterable[str]) -> Iterator[Server]:
    """`flowforge serve-http` on a free port, with a fixed token for each of these people."""
    tokens = {user: secrets.token_urlsafe(16) for user in sorted(set(users))}
    log = dataset.directory / "server.log"
    with log.open("a") as errors:
        process = subprocess.Popen(
            [sys.executable, "-m", "flowforge", "serve-http", "--port", "0"],
            env=os.environ
            | {
                "FLOWFORGE_DB": str(dataset.database),
                "FLOWFORGE_TOKENS": ",".join(f"{user}={token}" for user, token in tokens.items()),
            },
            stdout=subprocess.PIPE,
            stderr=errors,
            text=True,
        )
        try:
            assert process.stdout is not None
            for line in process.stdout:
                if line.startswith("MCP: "):
                    break
            else:
                raise RuntimeError(f"serve-http did not start: {log.read_text()}")
            yield Server(line.split()[1], process, tokens)
        finally:
            process.terminate()
            try:
                process.wait(20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def logged_errors(dataset: Dataset) -> dict[str, int]:
    """What the server logged behind INTERNAL_ERROR: the last line of each traceback."""
    log = dataset.directory / "server.log"
    lines = log.read_text("utf-8").splitlines() if log.exists() else []
    kinds = Counter(
        line.split(":")[0]
        for before, line in zip(lines, lines[1:], strict=False)
        if before.startswith("  ") and line[:1].isalpha() and "Error" in line.split(":")[0]
    )
    return dict(kinds)


@asynccontextmanager
async def connected(server: Server, user: str, agrees: bool) -> AsyncIterator[Http]:
    headers = {"Authorization": f"Bearer {server.tokens[user]}"}
    async with create_mcp_http_client(headers=headers) as http:
        transport = streamable_http_client(server.url, http_client=http)
        async with Client(transport, elicitation_callback=_agree if agrees else None) as client:
            await client.list_tools()  # the client checks every answer against these schemas
            yield Http(client)


# --- either ---


@asynccontextmanager
async def callers(
    dataset: Dataset, server: Server | None, users: list[UserId], *, agrees: bool = True
) -> AsyncIterator[list[Caller]]:
    """One caller per entry, over HTTP when there is a server. A user can have several."""
    if server is None:
        store, threads = dataset.store(), anyio.CapacityLimiter(max(len(users), 1))
        yield [Direct(store, user, threads, agrees) for user in users]
        return
    async with _all_connected(server, users, agrees) as clients:
        yield clients


@asynccontextmanager
async def _all_connected(
    server: Server, users: list[UserId], agrees: bool
) -> AsyncIterator[list[Caller]]:
    # Each connection lives in a task of its own, because its cancel scopes have to nest.
    clients: dict[int, Caller] = {}
    ready, done = anyio.Semaphore(0), anyio.Event()

    async def hold(place: int, user: UserId) -> None:
        async with connected(server, user, agrees) as client:
            clients[place] = client
            ready.release()
            await done.wait()

    async with anyio.create_task_group() as tasks:
        for place, user in enumerate(users):
            tasks.start_soon(hold, place, user)
        for _ in users:
            await ready.acquire()
        try:
            yield [clients[place] for place in range(len(users))]
        finally:
            done.set()
