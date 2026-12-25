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
from flowforge.store import Tx, newest_audit_id
from flowforge.usecases.changes import changes_after
from flowforge.usecases.guards import (
    check_inbox_visible,
    check_instance_visible,
    check_version_visible,
)

logger = logging.getLogger(__name__)

POLL_SECONDS = 0.25  # as the live page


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
        self._streams = 0
        self._last_id: int | None = None  # the newest audit row that was dealt with
        self._turn = anyio.Lock()

    async def on_subscriptions_listen(
        self,
        ctx: ServerRequestContext[Any],
        params: SubscriptionsListenRequestParams,
        call_next: MethodHandler[SubscriptionsListenRequestParams, SubscriptionsListenResult],
    ) -> SubscriptionsListenResult:
        """Leaves out what the caller may not read. The acknowledgement lists what is left, and
        there a hidden URI is missing in the same way as one that does not exist."""
        uris = params.notifications.resource_subscriptions
        if not uris:
            return await call_next(ctx, params)
        self._streams += 1
        try:
            newest, readable = await to_thread.run_sync(self._admit, uris)
            params.notifications.resource_subscriptions = readable
            if not readable:
                return await call_next(ctx, params)
            if self._last_id is None:
                self._last_id = newest
            return await self._while_looking(partial(call_next, ctx, params))
        finally:
            self._streams -= 1
            if not self._streams:
                self._last_id = None

    def _admit(self, uris: Sequence[str]) -> tuple[int, list[str]]:
        principal = resolve_principal(self._app)
        with self._app.store.read() as tx:
            return newest_audit_id(tx), [uri for uri in uris if _may_read(tx, principal, uri)]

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
                            await self._publish_changes()
                        is_behind = is_failing = False
                    except Exception:
                        if not is_failing:
                            logger.exception("Changes could not be read. Trying again.")
                        is_failing = True
                    await anyio.sleep(POLL_SECONDS)

    async def _publish_changes(self) -> None:
        last_id, uris = await to_thread.run_sync(self._changed_uris)
        for uri in uris:
            await self.bus.publish(ResourceUpdated(uri=uri))
        self._last_id = last_id  # last, so the next in turn repeats what was cut short

    def _changed_uris(self) -> tuple[int, list[str]]:
        assert self._last_id is not None, "a stream is open"
        with self._app.store.read() as tx:
            changes = changes_after(tx, self._last_id)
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
        return changes.last_id, uris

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
