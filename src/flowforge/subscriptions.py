"""Tells a client that a resource it follows has changed, for `subscriptions/listen`.

The only file that uses the middleware of the SDK, which may change in any minor release.
"""

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from typing import Any

import anyio
from anyio import to_thread
from mcp import MCPError
from mcp.server import (
    MCPMessage,
    MethodHandler,
    MethodMiddleware,
    OutgoingMiddleware,
    SendNext,
    ServerRequestContext,
)
from mcp.server.context import ServerMiddleware
from mcp.server.subscriptions import InMemorySubscriptionBus, ResourceUpdated
from mcp.types import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    SubscriptionsListenRequestParams,
    SubscriptionsListenResult,
)

from flowforge.calls import App, is_still_signed_in, resolve_principal
from flowforge.core.directory import Principal
from flowforge.core.errors import DomainError
from flowforge.policy import require_role
from flowforge.resources import (
    DEFINITION_SCHEMA,
    PROCESS_VERSION,
    PROCESSES,
    REQUEST,
    REQUEST_TIMELINE,
    USER_INBOX,
)
from flowforge.store import LogPlace, Tx, newest_place
from flowforge.usecases.changes import Changes, changes_after
from flowforge.usecases.guards import (
    check_inbox_visible,
    check_instance_visible,
    check_version_visible,
)

logger = logging.getLogger(__name__)

POLL_SECONDS = 0.25  # as the live page
# For one stream: two full pages of a list, with 50 requests on each and two URIs for each request.
# A URI costs a look at the database when the stream opens, and a notice after a reset.
MOST_URIS = 200


def _for_everyone(_tx: Tx, _principal: Principal) -> None:
    pass


# The tool whose role applies to each resource, and what a read checks before it shows anything.
CHECKS: Mapping[str, tuple[str, Callable[..., object]]] = {
    DEFINITION_SCHEMA: ("get_definition_schema", _for_everyone),
    PROCESSES: ("get_process", _for_everyone),
    PROCESS_VERSION: ("get_process", check_version_visible),
    REQUEST: ("get_instance", check_instance_visible),
    REQUEST_TIMELINE: ("get_instance", check_instance_visible),
    USER_INBOX: ("list_pending_approvals", check_inbox_visible),
}
_PATTERNS = {
    re.compile(re.sub(r"{(\w+)}", r"(?P<\1>[^/]+)", uri)): check for uri, check in CHECKS.items()
}


def _may_read(tx: Tx, principal: Principal, uri: str) -> bool:
    """False as well for a URI that nothing has."""
    for pattern, (tool, check) in _PATTERNS.items():
        if match := pattern.fullmatch(uri):
            try:
                require_role(tool, principal)
                check(tx, principal, **match.groupdict())
            except DomainError:
                return False
            return True
    return False


class Subscriptions(MethodMiddleware):
    """Give its `bus` and its `middleware` to the server.

    One look at the database finds the changes for every client of this process, whichever process
    made them. The streams take turns at looking. So nothing looks when no stream is open, and
    nothing is left to stop when the server ends.
    """

    def __init__(self, app: App) -> None:
        self._app = app
        self.bus = InMemorySubscriptionBus()
        self.middleware: list[ServerMiddleware[Any]] = [
            self,
            OutgoingMiddleware(self._check_delivery),
        ]
        self._followed: dict[object, Sequence[str]] = {}  # by stream, without those of nothing
        self._last: LogPlace | None = None  # in the audit log, up to where the streams were told
        self._telling = anyio.Lock()  # for whoever moves it
        self._turn = anyio.Lock()  # at looking

    async def on_subscriptions_listen(
        self,
        ctx: ServerRequestContext[Any],
        params: SubscriptionsListenRequestParams,
        call_next: MethodHandler[SubscriptionsListenRequestParams, SubscriptionsListenResult],
    ) -> SubscriptionsListenResult:
        """Leaves out what the caller may not read. The acknowledgement lists what is left, and
        there a hidden URI is missing in the same way as one that does not exist. The limit counts
        those too, so that it does not tell them apart either."""
        uris = list(dict.fromkeys(params.notifications.resource_subscriptions or ()))
        if not uris:
            return await call_next(ctx, params)
        if len(uris) > MOST_URIS:
            raise MCPError(
                INVALID_PARAMS,
                f"One subscription can follow at most {MOST_URIS} URIs, and this one has "
                f"{len(uris)}. Nothing is followed now. Subscribe to fewer, and open another "
                "subscription for the rest.",
            )
        readable = await to_thread.run_sync(self._readable, uris)
        params.notifications.resource_subscriptions = readable
        if not readable:
            return await call_next(ctx, params)
        stream = object()
        try:
            await self._join(stream, readable)
            return await self._while_looking(partial(call_next, ctx, params))
        finally:
            self._followed.pop(stream, None)

    def _readable(self, uris: Sequence[str]) -> list[str]:
        principal = resolve_principal(self._app)
        with self._app.store.read() as tx:
            return [uri for uri in uris if _may_read(tx, principal, uri)]

    async def _join(self, stream: object, uris: Sequence[str]) -> None:
        """The others are first told what has changed until now, so the new one is not told that."""
        async with self._telling:
            if self._followed:
                await self._tell_changes()
            else:
                self._last = await to_thread.run_sync(self._newest_place)
            self._followed[stream] = uris

    def _newest_place(self) -> LogPlace | None:
        with self._app.store.read() as tx:
            return newest_place(tx)

    async def _while_looking(self, serve: Callable[[], Any]) -> SubscriptionsListenResult:
        end: SubscriptionsListenResult | MCPError
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(self._look_for_changes)
            try:
                end = await serve()
            except MCPError as error:  # the group would wrap it, and the client not see its text
                end = error
            tasks.cancel_scope.cancel()
        if isinstance(end, MCPError):
            raise end
        return end

    async def _look_for_changes(self) -> None:
        async with self._turn:
            with self._app.store.watch() as changed:
                is_behind = is_failing = False
                while True:
                    try:
                        is_behind = await to_thread.run_sync(changed) or is_behind
                        if is_behind:
                            async with self._telling:
                                await self._tell_changes()
                        is_behind = is_failing = False
                    except Exception:
                        if not is_failing:
                            logger.exception("Changes could not be read. Trying again.")
                        is_failing = True
                    await anyio.sleep(POLL_SECONDS)

    async def _tell_changes(self) -> None:
        changes = await to_thread.run_sync(self._changes)
        if changes.everything:
            uris = sorted({uri for followed in self._followed.values() for uri in followed})
        else:
            uris = self._changed_uris(changes)
        for uri in uris:
            await self.bus.publish(ResourceUpdated(uri=uri))
        self._last = changes.last  # last, so the next in turn repeats what was cut short

    def _changes(self) -> Changes:
        with self._app.store.read() as tx:
            return changes_after(tx, self._last)

    def _changed_uris(self, changes: Changes) -> list[str]:
        uris = [
            template.format(instance_id=instance_id)
            for instance_id in sorted(changes.requests)
            for template in (REQUEST, REQUEST_TIMELINE)
        ]
        uris += [USER_INBOX.format(user_id=user_id) for user_id in sorted(changes.inboxes)]
        uris += [
            PROCESS_VERSION.format(process_key=key, version_no=number)
            for key, number in sorted(changes.versions)
        ]
        if changes.published:
            uris.append(PROCESSES)
        return uris

    async def _check_delivery(
        self, message: MCPMessage[ServerRequestContext[Any]], call_next: SendNext
    ) -> Any:
        """The stream may have been opened hours ago, by someone who has lost a role since.

        The right to read comes first. The error tells of a change too, so whoever may not know of
        one gets neither, whatever became of their sign-in.
        """
        if message.method == "notifications/resources/updated":
            if not await to_thread.run_sync(self._may_read_now, message.params["uri"]):
                return None
            if not await is_still_signed_in(self._app):
                raise MCPError(
                    INVALID_REQUEST,
                    "The token of this subscription has expired, or its sign-in has ended. "
                    "Subscribe again with a new token, and read what you follow, because it has "
                    "changed.",
                )
        return await call_next(message)

    def _may_read_now(self, uri: str) -> bool:
        principal = resolve_principal(self._app)
        with self._app.store.read() as tx:
            return _may_read(tx, principal, uri)
