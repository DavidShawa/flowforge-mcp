"""The live view: a read-only page that shows every change to the database as it happens."""

import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.concurrency import run_in_threadpool
from fastapi.sse import EventSourceResponse, ServerSentEvent
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from flowforge.store import Store
from flowforge.web.board import read_board

HOST = "127.0.0.1"  # the page shows everything to whoever opens it, so nobody else may reach it
POLL_SECONDS = 0.25


def create_app(store: Store, stopping: Callable[[], bool]) -> FastAPI:
    """Open streams end once `stopping` says so. The server waits for them before it exits."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    # Keeps a website from reading the page by pointing its own name at this machine.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[HOST, "localhost"])

    def board() -> str:
        with store.read() as tx:
            return read_board(tx).model_dump_json()

    @app.get("/events", response_class=EventSourceResponse)
    async def events() -> AsyncIterator[ServerSentEvent]:
        """The whole board, now and after every commit by any process."""
        with store.watch() as changed:
            while not stopping():
                # Look for a change before reading, so a commit in between is sent twice, not lost.
                if await run_in_threadpool(changed):
                    yield ServerSentEvent(raw_data=await run_in_threadpool(board))
                await asyncio.sleep(POLL_SECONDS)

    app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True))
    return app


def serve(store: Store, port: int) -> None:
    """Raises OSError when the port is taken."""
    with socket.create_server((HOST, port)) as listener:
        print(f"Open http://{HOST}:{listener.getsockname()[1]}", flush=True)
        app = create_app(store, stopping=lambda: server.should_exit)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        server.run([listener])
