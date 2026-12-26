"""The live view: a read-only page that shows every change to the database as it happens."""

import socket
from collections.abc import AsyncIterator, Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Annotated

import uvicorn
from fastapi import Depends, FastAPI, Header
from fastapi.sse import EventSourceResponse, ServerSentEvent
from fastapi.staticfiles import StaticFiles
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from flowforge.store import Store, StoreBusy
from flowforge.web.api import create_api, create_health
from flowforge.web.stream import BoardStream

HOST = "127.0.0.1"  # the page shows everything to whoever opens it, so nobody else may reach it
LOCAL_NAMES = (HOST, "localhost")
SECONDS_TO_FINISH = 2


def create_app(
    store: Store,
    stopping: Callable[[], bool],
    names: Sequence[str] = LOCAL_NAMES,
    *,
    with_page: bool = True,
) -> FastAPI:
    """Open streams end once `stopping` says so. The server waits for them before it exits.

    Without the page there is only the health check, because REST and the stream show the same data.
    """
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    # Keeps a website from reading the page by pointing its own name at this machine.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=names, www_redirect=False)
    app.add_exception_handler(StoreBusy, _busy)
    app.include_router(create_health(store))
    if not with_page:
        return app

    stream = BoardStream(store)

    async def follow() -> AsyncIterator[None]:
        async with stream.followed():
            yield

    # FastAPI ends a dependency after the response, and in the task that began it. The generator has
    # neither promise, so it cannot hold the task that looks for changes.
    @app.get("/events", response_class=EventSourceResponse, dependencies=[Depends(follow)])
    async def events(
        last_event_id: Annotated[str | None, Header()] = None,
    ) -> AsyncIterator[ServerSentEvent]:
        """The board, and then what changes on it, whichever process commits it."""
        async for event in stream.events(last_event_id, stopping):
            yield event

    app.include_router(create_api(store))
    app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True))
    return app


async def _busy(_request: Request, _error: Exception) -> Response:
    problem = "Another process is using the database. Try again shortly."
    return JSONResponse({"detail": problem}, status_code=503, headers={"Retry-After": "1"})


def serve(store: Store, port: int) -> None:
    """Raises OSError when the port is taken."""
    with socket.create_server((HOST, port)) as listener:
        print(f"Open http://{HOST}:{listener.getsockname()[1]}", flush=True)
        run(partial(create_app, store), listener)


def run(build: Callable[[Callable[[], bool]], Starlette], listener: socket.socket) -> None:
    """Serve until a signal stops it. `build` gets a function that says whether one has."""
    app = build(lambda: server.should_exit)
    server = uvicorn.Server(
        # Without a limit, an MCP client that listens for changes would keep the server alive.
        uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=SECONDS_TO_FINISH)
    )
    server.run([listener])
